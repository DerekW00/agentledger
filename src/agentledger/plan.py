"""Plan limits: how much of a subscription's rate limits is used, from the readings that the tools keep on disk.

Codex writes a reading into its rollouts. Claude Code keeps only its last reading, and renews it when somebody asks for
it, so ``refresh`` can ask: it runs Claude Code's own ``/usage`` command. That is off unless the user sets
``claude_plan_minutes``, because Claude Code then sends a request to its provider.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import config

Row = Dict[str, Any]

_REFRESHED = "claude_plan"
# No tools, no user settings (so no hooks and no servers), and no transcript of the run.
USAGE_COMMAND = ("-p", "/usage", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
                 "--setting-sources", "")
USAGE_SECONDS = 45.0
_WAIT_AFTER_MODEL_CALL = 86400.0
_SAME_WINDOW = 0.02    # two readings are of one window when their ends differ by less than this part of it
_NEAR = 0.05           # a reading this close to now, or to the end of a window, stands for that moment
_MIN_ELAPSED = 0.05    # no pace before this part of the window has passed
PAST_WINDOWS = 8


# ---- asking Claude Code for a new reading -----------------------------------------------------------------

def refresh(conn: sqlite3.Connection, cfg: config.Config) -> None:
    """Make Claude Code renew its own reading when ``claude_plan_minutes`` have passed. Never raises for a failure."""
    if cfg.claude_plan_minutes <= 0:
        return
    last = last_refresh(conn)
    now = time.time()
    if last and 0 <= now - last["at"] < last["wait"]:
        return
    error = _ask()
    wait = _WAIT_AFTER_MODEL_CALL if error == MODEL_CALL else cfg.claude_plan_minutes * 60.0
    # A little less than the interval, or a timer with the same interval would skip every second run.
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                 (_REFRESHED, json.dumps({"at": now, "wait": wait * 0.9, "error": error})))
    conn.commit()


def last_refresh(conn: sqlite3.Connection) -> Optional[Row]:
    """The last request for a new reading (``at``, ``wait``, ``error``), or None."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_REFRESHED,)).fetchone()
    try:
        found = json.loads(row[0]) if row else None
        return {"at": float(found["at"]), "wait": float(found["wait"]), "error": found["error"]} if found else None
    except (TypeError, ValueError, KeyError):
        return None


MODEL_CALL = "this version of claude sent /usage to a model; the next try is in a day"


def _program() -> Optional[str]:
    """Claude Code. A login item has a short PATH, so the usual place of the installer is tried too."""
    return shutil.which("claude") or shutil.which("claude", path=str(Path.home() / ".local" / "bin"))


def _ask() -> Optional[str]:
    """Run the usage command. Return None, or why there is no new reading."""
    program = _program()
    if program is None:
        return "claude is not installed on this machine"
    folder = config.paths().data_dir
    try:
        done = subprocess.run([program, *USAGE_COMMAND], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=USAGE_SECONDS, cwd=str(folder))
    except subprocess.TimeoutExpired:
        return "claude gave no answer in %d seconds" % USAGE_SECONDS
    except OSError as error:
        return "claude did not start: " + type(error).__name__
    try:
        answer = json.loads(done.stdout.decode("utf-8", "replace"))
        answer = answer[-1] if isinstance(answer, list) else answer
        turns, failed = answer["num_turns"], answer.get("is_error")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return "claude gave no usable answer (exit %d)" % done.returncode
    if turns:
        return MODEL_CALL
    return "claude reported an error" if failed or done.returncode else None


# ---- the report -------------------------------------------------------------------------------------------

def plan(conn: sqlite3.Connection, now: Optional[float] = None, tool: Optional[str] = None) -> Row:
    """How much of each plan limit is used now, and at the end of past windows. A limit belongs to an account, so
    there is no filter by machine.

    Keys: ``limits``: one row per tool and limit, from its newest reading: ``tool``, ``name``, ``scope`` (the model
    family that the limit is for, or None), ``plan``, ``window_s``, ``start``, ``resets_at``, ``ended`` (the window is
    over and there is no reading of the next one), ``used`` (0 to 1, None when ``ended``), ``read_at``, ``age_s``,
    ``old`` (the reading is too old to stand for now), ``elapsed`` (part of the window that had passed at the
    reading), ``at_reset`` (``used`` at the end of the window if the pace stays; None early in a window),
    ``full_at`` (when that pace reaches the limit, if that is before the reset), ``cost`` and ``unpriced_calls`` (of the
    calls that the store has in the window). ``past``: one row per window that is over, newest first: ``tool``,
    ``name``, ``scope``, ``plan``, ``window_s``, ``start``, ``resets_at``, ``end`` (the start of the next window
    when that came before the reset: ``early``), ``used`` (the highest reading), ``at_least`` (no
    reading near the end, so it can have been more), ``read_at``, ``cost``, ``unpriced_calls``. ``refresh``:
    ``last_refresh``.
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
        past += [row for row in reversed(over) if row["used"] > 0][:PAST_WINDOWS]
    limits.sort(key=lambda row: (row["tool"], row["scope"] or "", row["window_s"]))
    past.sort(key=lambda row: (-row["end"], row["tool"], row["scope"] or ""))
    return {"limits": limits, "past": past, "refresh": last_refresh(conn)}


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
    cost = conn.execute(
        "SELECT total(cost), count(*) - count(cost) FROM calls WHERE tool = ? AND ts >= ? AND ts < ? "
        "AND (? IS NULL OR instr(lower(model), lower(?)) > 0)",
        (last["tool"], start, end, last["scope"], last["scope"])).fetchone()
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
