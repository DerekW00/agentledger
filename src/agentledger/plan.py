"""Plan limits: how much of a subscription's rate limits is used.

Codex writes readings into its rollouts. Claude Code keeps only its last reading, and Antigravity keeps none; both give
a new one when somebody asks. ``refresh`` asks with their own usage commands. That is off unless the user sets
``claude_plan_minutes`` or ``antigravity_plan_minutes``, because the tool then sends a request to its provider.
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from . import collector, config

Row = Dict[str, Any]

USAGE_SECONDS = 45.0
_WAIT_AFTER_MODEL_CALL = 86400.0
_SAME_WINDOW = 0.02    # two readings are of one window when their ends differ by less than this part of it
_NEAR = 0.05           # a reading this close to now, or to the end of a window, stands for that moment
_MIN_ELAPSED = 0.05    # no pace before this part of the window has passed
PAST_WINDOWS = 8
_PAST_FROM = 1440      # minutes; there is no list of shorter windows, as there are several of them each day


# ---- asking the tools for a new reading -------------------------------------------------------------------

class _Source(NamedTuple):
    tool: str
    program: str
    arguments: Tuple[str, ...]
    minutes: Callable[[config.Config], int]
    readings: Callable[[Row, float], List[Row]]  # from the answer; [] when the collector reads them from a file


def _antigravity_readings(answer: Row, now: float) -> List[Row]:
    """One reading per group of models and window. A window that has not started has no end, and gives none."""
    found = []
    for group in answer["command"]["data"]["groups"]:
        scope = re.sub(r"\s+models$", "", str(group["name"]), flags=re.IGNORECASE)[:100]
        for bucket in group["buckets"]:
            left, ends = bucket.get("remaining_fraction"), collector._ts(bucket.get("reset_time"))
            window_min = {"weekly": 10080, "5h": 300}.get(bucket.get("window"), 0)
            reading = collector.plan_limit("antigravity", scope, None, window_min,
                                           None if left is None else round((1 - float(left)) * 100, 2), ends, now)
            if reading is not None:
                found.append(reading)
    return found


SOURCES = (
    # No tools, no user settings (so no hooks and no servers), and no transcript of the run.
    _Source("claude", "claude", ("-p", "/usage", "--output-format", "json", "--no-session-persistence",
                                 "--strict-mcp-config", "--setting-sources", ""),
            lambda cfg: cfg.claude_plan_minutes, lambda answer, now: []),
    _Source("antigravity", "agy", ("usage", "--output-format", "json"),
            lambda cfg: cfg.antigravity_plan_minutes, _antigravity_readings),
)


def refresh(conn: sqlite3.Connection, cfg: config.Config) -> None:
    """Ask each tool whose interval has passed for a new reading. Never raises for a failure."""
    now = time.time()
    last = {row["tool"]: row for row in last_refreshes(conn)}
    due = [source for source in SOURCES if source.minutes(cfg) > 0
           and not (source.tool in last and 0 <= now - last[source.tool]["at"] < last[source.tool]["wait"])]
    if not due:
        return
    with ThreadPoolExecutor(len(due)) as pool:
        answers = list(pool.map(lambda source: _ask(source, now), due))
    for source, (readings, error) in zip(due, answers):
        wait = _WAIT_AFTER_MODEL_CALL if error == MODEL_CALL else source.minutes(cfg) * 60.0
        # A little less than the interval, or a timer with the same interval would skip every second run.
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (source.tool + "_plan", json.dumps({"at": now, "wait": wait * 0.9, "error": error})))
        conn.executemany(
            "INSERT OR REPLACE INTO limits (tool, id, name, scope, plan, window_min, used, resets_at, ts, machine, "
            "src_ts) VALUES (:tool, :id, :name, :scope, :plan, :window_min, :used, :resets_at, :ts, :machine, :src_ts)",
            [dict(reading, machine=cfg.local_name) for reading in readings])
    conn.commit()


def last_refreshes(conn: sqlite3.Connection) -> List[Row]:
    """The last request to each tool that was asked: ``tool``, ``at``, ``wait``, ``error``."""
    found = []
    for source in SOURCES:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (source.tool + "_plan",)).fetchone()
        try:
            last = json.loads(row[0]) if row else None
            if last:
                found.append({"tool": source.tool, "at": float(last["at"]), "wait": float(last["wait"]),
                              "error": last["error"]})
        except (TypeError, ValueError, KeyError):
            continue
    return found


MODEL_CALL = "this version sent the usage command to a model; the next try is in a day"


def _program(name: str) -> Optional[str]:
    """A login item has a short PATH, so the usual place of the installers is tried too."""
    return shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local" / "bin"))


def _ask(source: _Source, now: float) -> Tuple[List[Row], Optional[str]]:
    """Run the usage command. Return the readings that the answer holds, and why there is no new one, or None."""
    program = _program(source.program)
    if program is None:
        return [], source.program + " is not installed on this machine"
    folder = config.paths().data_dir
    try:
        done = subprocess.run([program, *source.arguments], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=USAGE_SECONDS, cwd=str(folder))
    except subprocess.TimeoutExpired:
        return [], "%s gave no answer in %d seconds" % (source.program, USAGE_SECONDS)
    except OSError as error:
        return [], "%s did not start: %s" % (source.program, type(error).__name__)
    try:
        answer = json.loads(done.stdout.decode("utf-8", "replace"))
        answer = answer[-1] if isinstance(answer, list) else answer
        if answer["num_turns"]:
            return [], MODEL_CALL
        if done.returncode or answer.get("is_error") or answer.get("status", "SUCCESS") != "SUCCESS":
            return [], source.program + " reported an error"
        return source.readings(answer, now), None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return [], "%s gave no usable answer (exit %d)" % (source.program, done.returncode)


# ---- the report -------------------------------------------------------------------------------------------

def plan(conn: sqlite3.Connection, now: Optional[float] = None, tool: Optional[str] = None) -> Row:
    """How much of each plan limit is used now, and at the end of past windows. A limit belongs to an account, so
    there is no filter by machine.

    Keys: ``limits``: one row per tool and limit, from its newest reading: ``tool``, ``name``, ``scope`` (the model
    family that the limit is for, or None; "Claude and GPT" is for both), ``plan``, ``window_s``, ``start``,
    ``resets_at``, ``ended`` (the window is over and there is no reading of the next one), ``used`` (0 to 1, None when
    ``ended``), ``read_at``, ``age_s``, ``old`` (the reading is too old to stand for now), ``elapsed`` (part of the
    window that had passed at the reading), ``at_reset`` (``used`` at the end of the window if the pace stays; None
    early in a window), ``full_at`` (when that pace reaches the limit, if that is before the reset), ``cost`` and
    ``unpriced_calls`` (of the calls that the store has in the window). ``past``: one row per window of a day or more
    that is over, newest first: ``tool``, ``name``, ``scope``, ``plan``, ``window_s``, ``start``, ``resets_at``,
    ``end`` (the start of the next window when that came before the reset: ``early``), ``used`` (the highest reading),
    ``at_least`` (no reading near the end, so it can have been more), ``read_at``, ``cost``, ``unpriced_calls``.
    ``refreshes``: ``last_refreshes``.
    """
    now = time.time() if now is None else now
    readings: Dict[tuple, List[sqlite3.Row]] = {}
    for row in conn.execute(
            "SELECT tool, name, scope, plan, window_min, used, resets_at, ts FROM limits WHERE ts <= ? AND used >= 0 "
            "AND resets_at IS NOT NULL AND window_min > 0 AND (? IS NULL OR tool = ?) ORDER BY tool, name, ts, id",
            (now + 300, tool, tool)):
        readings.setdefault((row["tool"], row["name"]), []).append(row)
    limits, past = [], []
    for rows in readings.values():
        windows = _windows(rows)
        limits.append(_current(conn, windows[-1], now))
        over = [_past(conn, window, _start(after)) for window, after in zip(windows, windows[1:])]
        if windows[-1][-1]["resets_at"] <= now:
            over.append(_past(conn, windows[-1], windows[-1][-1]["resets_at"]))
        past += [row for row in reversed(over) if row["used"] > 0 and row["window_s"] >= _PAST_FROM * 60][:PAST_WINDOWS]
    limits.sort(key=lambda row: (row["tool"], row["scope"] or "", row["window_s"]))
    past.sort(key=lambda row: (-row["end"], row["tool"], row["scope"] or ""))
    return {"limits": limits, "past": past, "refreshes": last_refreshes(conn)}


def _windows(rows: List[sqlite3.Row]) -> List[List[sqlite3.Row]]:
    """The readings of one limit, one list per window, in the order of the newest reading of each."""
    windows: List[List[sqlite3.Row]] = []
    for row in rows:
        room = max(300.0, row["window_min"] * 60.0 * _SAME_WINDOW)
        same = next((window for window in reversed(windows)
                     if abs(window[-1]["resets_at"] - row["resets_at"]) <= room), None)
        if same is None:
            windows.append([row])
        else:
            same.append(row)
    return sorted(windows, key=lambda window: window[-1]["ts"])


def _start(window: List[sqlite3.Row]) -> float:
    return window[-1]["resets_at"] - window[-1]["window_min"] * 60.0


def _base(conn: sqlite3.Connection, window: List[sqlite3.Row], end: float) -> Row:
    last = window[-1]
    start = _start(window)
    families = (last["scope"] or "").lower().split(" and ")
    cost = conn.execute(
        "SELECT total(cost), count(*) - count(cost) FROM calls WHERE tool = ? AND ts >= ? AND ts < ? AND (%s)"
        % " OR ".join(["instr(lower(model), ?) > 0"] * len(families)),
        (last["tool"], start, end, *families)).fetchone()
    return {"tool": last["tool"], "name": last["name"], "scope": last["scope"], "plan": last["plan"],
            "window_s": last["window_min"] * 60.0, "start": start, "resets_at": last["resets_at"],
            "read_at": last["ts"], "cost": cost[0], "unpriced_calls": cost[1]}


def _current(conn: sqlite3.Connection, window: List[sqlite3.Row], now: float) -> Row:
    row = _base(conn, window, window[-1]["resets_at"])
    used, length = window[-1]["used"] / 100.0, row["window_s"]
    elapsed = min(1.0, max(0.0, (row["read_at"] - row["start"]) / length))
    ended = row["resets_at"] <= now
    paced = not ended and elapsed >= _MIN_ELAPSED
    at_reset = used / elapsed if paced else None
    age = max(0.0, now - row["read_at"])
    return dict(row, ended=ended, used=None if ended else used, age_s=age, old=age > length * _NEAR, elapsed=elapsed,
                at_reset=at_reset, full_at=row["start"] + length * elapsed / used
                if at_reset is not None and at_reset > 1 and used < 1 else None)


def _past(conn: sqlite3.Connection, window: List[sqlite3.Row], next_start: float) -> Row:
    """A window that is over. A provider can start the next window early, and then this one ends there."""
    resets_at = window[-1]["resets_at"]
    end = next_start if _start(window) < next_start < resets_at else resets_at
    row = _base(conn, window, end)
    used = max(reading["used"] for reading in window) / 100.0
    return dict(row, end=end, early=end < resets_at - 300, used=used,
                at_least=used < 1 and row["read_at"] < end - row["window_s"] * _NEAR)
