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
import sys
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
TIGHT_AT = 0.9         # a limit is tight from here on, whatever its pace
FAST_FROM = 0.5        # below this the pace is no warning: it counts nights and weekends as working time
EXPIRES_WITHIN = 86400.0
EXPIRES_FROM = 0.3     # this much unused, or more, is worth a word before it is lost at the reset
LABELS = {"expiring": "Resets soon", "room": "OK", "fast": "Fast pace", "tight": "Tight", "unknown": "Not known"}
NOTIFY = ("fast", "tight", "expiring")
_NOTIFY_SECONDS = 10.0
_ORDER = {state: index for index, state in enumerate(LABELS)}
_SAY_AGE_FROM = 3600.0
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
                                 "--strict-mcp-config", "--setting-sources", "", "--tools", ""),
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

    Keys: ``limits``: one row per tool and limit, for its newest window: ``tool``, ``name``, ``scope`` (the model
    family that the limit is for, or None; "Claude and GPT" is for both), ``plan``, ``window_s``, ``start``,
    ``resets_at``, ``ended`` (the window is over and there is no reading of the next one), ``used`` (0 to 1, the
    highest reading, None when ``ended``), ``read_at``, ``age_s``, ``old`` (the reading is too old to stand for now,
    unless there are no ``calls_since``), ``elapsed`` (part of the window that had passed at the reading, or now
    without ``calls_since``), ``at_reset`` (``used`` at the end of the window if the pace stays; None early in a
    window), ``full_at`` (when that pace reaches the limit, if that is before the reset), ``cost`` and
    ``unpriced_calls`` (of the calls that the store has in the window). ``past``: one row per window of a day or more
    that is over, newest first: ``tool``, ``name``, ``scope``, ``plan``, ``window_s``, ``start``, ``resets_at``,
    ``end`` (the start of the next window when that came before the reset: ``early``), ``used`` (the highest reading),
    ``at_least`` (no reading near the end, so it can have been more), ``read_at``, ``cost``, ``unpriced_calls``. Each
    row of ``limits`` also has ``state``, ``left`` (what can still be used: less than ``1 - used`` when ``capped_by``
    names a limit of the whole tool with less left), ``blocked_by`` (the name of the limit that makes this one tight).
    ``advice``: what to use first at the top: ``tool``, ``name``, ``scope``, ``state`` (a key of ``LABELS``),
    ``resets_at``, ``window_s``, ``text``. ``reached``: per limit how many (``full``) of its listed past ``windows``
    reached 100%, and for how many that is not known (``unsure``). ``refreshes``: ``last_refreshes``.
    """
    now = time.time() if now is None else now
    readings: Dict[tuple, List[sqlite3.Row]] = {}
    for row in conn.execute(
            "SELECT tool, name, scope, plan, window_min, used, resets_at, ts FROM limits WHERE ts <= ? AND used >= 0 "
            "AND name IS NOT NULL AND window_min > 0 AND resets_at - window_min * 60.0 <= ? "
            "AND (? IS NULL OR tool = ?) ORDER BY tool, name, ts, id",
            (now + 300, now + 60, tool, tool)):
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
    advice = _advice(limits, now)
    reached: Dict[Tuple[str, str], List[Row]] = {}
    for row in past:
        reached.setdefault((row["tool"], row["name"]), []).append(row)
    return {"limits": limits, "advice": advice, "past": past, "refreshes": last_refreshes(conn),
            "reached": [{"tool": tool_, "name": name, "windows": len(ended),
                         "full": sum(row["used"] >= 1 for row in ended),
                         "unsure": sum(row["at_least"] for row in ended)}
                        for (tool_, name), ended in sorted(reached.items())]}


def label(row: Row) -> str:
    """A short name of a limit. The week is the usual window, so only another one is named."""
    window = "" if row["window_s"] == 7 * 86400 else ", " + row["name"].split(",")[0]
    return row["tool"] + (", " + row["scope"] if row["scope"] else "") + window


def _advice(limits: List[Row], now: float) -> List[Row]:
    """The state of each limit, what to use first at the top. The rules are in DESIGN 8.4."""
    for row in limits:
        row["left"], row["capped_by"], row["blocked_by"] = 1 - (row["used"] or 0.0), None, None
        # The limit of one model family can give no more than the week of the whole tool has left.
        whole = next((other for other in limits if row["scope"] and other["tool"] == row["tool"]
                      and other["scope"] is None and other["window_s"] >= _PAST_FROM * 60 and not other["ended"]), None)
        if whole is not None and 1 - whole["used"] < row["left"]:
            row["left"], row["capped_by"] = 1 - whole["used"], whole["name"]
        row["state"] = _state(row, now)
    tight = [row for row in limits if row["state"] == "tight"]
    for row in limits:
        blocker = next((other for other in tight if other is not row and other["tool"] == row["tool"]
                        and other["scope"] in (None, row["scope"])), None)
        if blocker is not None and row["state"] in ("room", "expiring", "fast"):
            row["state"], row["blocked_by"] = "tight", blocker["name"]
    # A short window without a warning says nothing that its week does not say.
    listed = [row for row in limits if row["state"] in ("tight", "fast") or row["window_s"] >= _PAST_FROM * 60]

    def order(row: Row) -> tuple:
        spare = min(row["left"], 1 - (row["at_reset"] or row["used"])) if row["state"] == "room" else 0
        return _ORDER[row["state"]], -spare, row["resets_at"], row["tool"], row["name"]

    return [{"tool": row["tool"], "name": row["name"], "scope": row["scope"], "state": row["state"],
             "resets_at": row["resets_at"], "window_s": row["window_s"],
             "label": label(row), "text": _words(row, now)}
            for row in sorted(listed, key=order)]


def _state(row: Row, now: float) -> str:
    if row["ended"]:
        return "unknown"
    if row["used"] >= TIGHT_AT:  # also from an old reading
        return "tight"
    if row["old"] and row["calls_since"]:
        return "unknown"
    if row["used"] >= FAST_FROM and (row["at_reset"] or 0) > 1:
        return "fast"
    if (row["window_s"] >= _PAST_FROM * 60 and row["resets_at"] - now < EXPIRES_WITHIN
            and row["left"] >= EXPIRES_FROM - 1e-9):
        return "expiring"
    return "room"


def _words(row: Row, now: float) -> str:
    """What is known about a limit, in one line."""
    if row["ended"]:
        return "the window ended %s, no reading since" % _when(row["resets_at"], now)
    if row["state"] == "unknown":
        return "%s used %s, and used since then" % (_percent(row["used"]), _when(row["read_at"], now))
    resets = ", resets " + _when(row["resets_at"], now)
    if row["old"] or (row["calls_since"] and row["age_s"] > _SAY_AGE_FROM):
        resets += " (read %s%s)" % (_when(row["read_at"], now), "" if row["calls_since"] else ", no calls since")
    if row["used"] >= 1:
        return "used up" + resets
    if row["blocked_by"]:
        return "held back by the limit \"%s\"%s" % (row["blocked_by"], resets)
    if row["state"] in ("tight", "fast"):
        full = "" if row["full_at"] is None else ", runs out about " + _when(row["full_at"], now)
        return _percent(row["used"]) + " used" + full + resets
    cap = "" if row["capped_by"] is None else ", but only %s of the limit \"%s\"" % (
        _percent(row["left"]), row["capped_by"])
    return _percent(1 - row["used"]) + " unused" + cap + resets


def _percent(part: float) -> str:
    return "%.0f%%" % (part * 100)


def _when(ts: float, now: float) -> str:
    """A local time: with the word "today", or with the date."""
    moment = time.localtime(ts)
    if moment[:3] == time.localtime(now)[:3]:
        return time.strftime("today %H:%M", moment)
    return "%s %d %s" % (time.strftime("%b", moment), moment.tm_mday, time.strftime("%H:%M", moment))


# ---- notifications -----------------------------------------------------------------------------------------

def notify(conn: sqlite3.Connection, now: Optional[float] = None,
           show: Optional[Callable[[str, str], bool]] = None) -> int:
    """Show a notification for each limit with a warning (``NOTIFY``), once per window and state. Return how many.

    ``show`` gets a title and a text and returns False when it could not show them; the next call then tries again.
    """
    now = time.time() if now is None else now
    row = conn.execute("SELECT value FROM meta WHERE key = 'plan_notified'").fetchone()
    try:
        # A window that is over needs no memory.
        sent = {key: float(ends) for key, ends in json.loads(row[0]).items() if float(ends) > now} if row else {}
    except (AttributeError, TypeError, ValueError):
        sent = {}
    count = 0
    for limit in plan(conn, now)["limits"]:
        if limit["state"] not in NOTIFY or limit["blocked_by"]:
            continue
        key = "\n".join((limit["tool"], limit["name"], limit["state"]))
        if key in sent and abs(sent[key] - limit["resets_at"]) <= _window_room(limit["window_s"]):
            continue
        if (show or _show)("%s: %s" % (label(limit), LABELS[limit["state"]].lower()), _words(limit, now)):
            sent[key] = limit["resets_at"]
            count += 1
    if count:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('plan_notified', ?)", (json.dumps(sent),))
        conn.commit()
    return count


def _show(title: str, words: str) -> bool:
    """A macOS notification. The texts are arguments of a fixed script, never a part of it."""
    if sys.platform != "darwin":
        return False
    title, words = ("".join(char for char in part if char.isprintable()) for part in (title, words))
    script = ("on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run")
    try:
        return subprocess.run(["/usr/bin/osascript", *(part for line in script for part in ("-e", line)),
                               "agentledger, " + title, words], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=_NOTIFY_SECONDS).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _window_room(window_s: float) -> float:
    """How far apart two ends can be that are still of one window."""
    return max(300.0, window_s * _SAME_WINDOW)


def _windows(rows: List[sqlite3.Row]) -> List[List[sqlite3.Row]]:
    """The readings of one limit, one list per window, in the order of the newest reading of each."""
    windows: List[List[sqlite3.Row]] = []
    for row in rows:
        room = _window_room(row["window_min"] * 60.0)
        same = next((window for window in reversed(windows)
                     if abs(window[-1]["resets_at"] - row["resets_at"]) <= room), None)
        if same is None:
            windows.append([row])
        else:
            same.append(row)
    return sorted(windows, key=lambda window: window[-1]["ts"])


def _start(window: List[sqlite3.Row]) -> float:
    return window[-1]["resets_at"] - window[-1]["window_min"] * 60.0


def model_filter(scope: Optional[str], column: str) -> Tuple[str, Dict[str, str]]:
    """The SQL condition for the calls that count for a limit with this ``scope``, and its parameters."""
    families = {"family%d" % index: part for index, part in enumerate((scope or "").lower().split(" and "))}
    return "(%s)" % " OR ".join("instr(lower(%s), :%s) > 0" % (column, name) for name in families), families


def _base(conn: sqlite3.Connection, window: List[sqlite3.Row], end: float) -> Row:
    last = window[-1]
    start = _start(window)
    of_limit, families = model_filter(last["scope"], "model")
    cost = conn.execute("SELECT total(cost), count(*) - count(cost) FROM calls WHERE tool = :tool AND ts >= :start "
                        "AND ts < :end AND " + of_limit,
                        dict(families, tool=last["tool"], start=start, end=end)).fetchone()
    return {"tool": last["tool"], "name": last["name"], "scope": last["scope"], "plan": last["plan"],
            "window_s": last["window_min"] * 60.0, "start": start, "resets_at": last["resets_at"],
            "read_at": last["ts"], "cost": cost[0], "unpriced_calls": cost[1]}


def _current(conn: sqlite3.Connection, window: List[sqlite3.Row], now: float) -> Row:
    row = _base(conn, window, window[-1]["resets_at"])
    # Use never goes down inside a window. A session that is behind can still report an older, lower figure.
    used, length = max(reading["used"] for reading in window) / 100.0, row["window_s"]
    of_limit, families = model_filter(row["scope"], "model")
    since = conn.execute("SELECT count(*) FROM calls WHERE tool = :tool AND ts > :read_at AND " + of_limit,
                         dict(families, tool=row["tool"], read_at=row["read_at"])).fetchone()[0]
    # Without a call since the reading it still holds, so the pace is the one up to now.
    known_at = row["read_at"] if since else max(row["read_at"], now)
    elapsed = min(1.0, max(0.0, (known_at - row["start"]) / length))
    ended = row["resets_at"] <= now
    paced = not ended and elapsed >= _MIN_ELAPSED
    at_reset = used / elapsed if paced else None
    age = max(0.0, now - row["read_at"])
    return dict(row, ended=ended, used=None if ended else used, age_s=age, old=age > length * _NEAR, calls_since=since,
                elapsed=elapsed, at_reset=at_reset, full_at=row["start"] + length * elapsed / used
                if at_reset is not None and at_reset > 1 and used < 1 else None)


def _past(conn: sqlite3.Connection, window: List[sqlite3.Row], next_start: float) -> Row:
    """A window that is over. A provider can start the next window early, and then this one ends there."""
    resets_at = window[-1]["resets_at"]
    end = next_start if _start(window) < next_start < resets_at else resets_at
    row = _base(conn, window, end)
    used = max(reading["used"] for reading in window) / 100.0
    return dict(row, end=end, early=end < resets_at - 300, used=used,
                at_least=used < 1 and row["read_at"] < end - row["window_s"] * _NEAR)
