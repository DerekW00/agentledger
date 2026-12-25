"""Reports over the store. Every function returns a JSON-serializable dict and changes no stored row.

Conventions for all reports:

- Times are UTC epoch seconds, a range is ``[start, end)``, and ``day`` is a local date (``YYYY-MM-DD``).
- Money is USD at API list price, unrounded. Calls without a price are left out of every sum and counted in
  ``unpriced_calls``; ``unpriced`` lists their models.
- ``share``, ``cache_hit``, ``*_share`` and ``*_pct`` are fractions from 0 to 1. A ratio with nothing to divide by,
  and a median of nothing, is None.
- ``turns`` counts human prompts whose own time is in the range. In a breakdown by model, effort or role it counts
  the turns that used that value, so one turn can count in several rows.

The connection must use ``sqlite3.Row`` rows, as ``store.connect`` sets up. A report keeps the calls of its range in
temporary tables while it runs, so one connection runs one report at a time.
"""
from __future__ import annotations

import datetime
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from functools import cached_property
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import __version__, plan, prices, sync

Row = Dict[str, Any]
Key = Tuple[str, str]

TOKEN_FIELDS = ("in_tok", "cr_tok", "cw_tok", "cw1h_tok", "out_tok", "think_tok")
SUM_FIELDS = ("calls", "cost", "unpriced_calls") + TOKEN_FIELDS
PROMPT_FLAGS = ("workflow_keyword", "ultra_effort")
CONTEXT_BUCKETS = (("under 32k", 32_000), ("32k to 100k", 100_000), ("100k to 200k", 200_000),
                   ("200k to 400k", 400_000), ("over 400k", None))
REBUILD_CAUSES = ("compaction", "model_change", "idle_over_1h", "idle_over_5m", "other")
REBUILD_MIN_TOKENS = 20_000
DAY_S = 86400.0
DRIFT_WINDOW_S = 2 * DAY_S
DRIFT_MIN_LINES = 20
DRIFT_MIN_FILES = 5
DRIFT_MIN_CALLS = 20
CORRECTION_WINDOW_S = 30 * 60
CORRECTION_PHRASES = (
    "no", "nope", "wrong", "that's wrong", "that is wrong", "not what", "that's not", "undo", "revert", "stop",
    "you didn't", "you did not", "why did you", "still broken", "still failing", "still wrong", "doesn't work",
    "does not work", "didn't work", "incorrect",
)
# Every other status counts as failed, also "stopped" and "killed": such a run did not finish. A launch status
# stays when the transcript has no end notice, for example while the agent is still at work.
SUCCESS_STATUSES = frozenset((
    "completed", "complete", "success", "succeeded", "ok", "done", "async_launched", "remote_launched",
    "teammate_spawned", "launched", "started", "running", "in_progress",
))
STORE_TABLES = ("calls", "prompts", "threads", "spawns", "runs", "events", "limits", "definitions", "files", "machines",
                "mirror_alias", "prices")
DEFINITION_TOOLS = ("claude", "codex")  # the tools whose definition files the collector reads
ALIAS_TOOLS = ("antigravity",)  # a spawn asks for an alias, such as "pro", that no model id has to contain
NO_BRANCH = ("main", "master", "HEAD", "")  # sessions on these are grouped by folder only
DETACHED = ("HEAD", "")  # no branch at all: a detached worktree, or a tool that did not write the branch
VERDICTS = ("match", "override", "mismatch", "none")
MAIN_DEFINITION = "default:main"

_CORRECTION = re.compile(r"\s*(?:%s)(?![\w'-])" % "|".join(re.escape(p) for p in CORRECTION_PHRASES), re.IGNORECASE)

_IN_RANGE = ("{a}.ts >= :start AND {a}.ts < :end AND (:machine IS NULL OR {a}.machine = :machine) "
             "AND (:tool IS NULL OR {a}.tool = :tool)")
_IN_SESSION = ("{a}.tool = :tool AND {a}.thread IN (SELECT id FROM threads WHERE tool = :tool "
               "AND COALESCE(root_thread, id) = :session UNION SELECT :session)")

# INDEXED BY appears where a join must not scan: without statistics SQLite rates the first column of the primary
# key (tool) as selective as (tool, thread), and then reads most of the table once per joined row.
_CTX = "({a}.in_tok + {a}.cr_tok + {a}.cw_tok + {a}.cw1h_tok)"
_ROLE = "CASE WHEN t.id IS NULL OR t.kind = 'main' THEN 'main' ELSE 'sub' END"

_CREATE_CALLS = """
CREATE TEMP TABLE scope_calls AS
SELECT c.tool, c.id, c.thread, c.ts, date(c.ts, 'unixepoch', 'localtime') AS day,
       c.model, c.req_model, c.effort, c.speed, c.skill, c.machine, c.cost, c.root_prompt,
       c.in_tok, c.cr_tok, c.cw_tok, c.cw1h_tok, c.out_tok, c.think_tok,
       """ + _CTX.format(a="c") + """ AS ctx,
       c.in_tok + c.cw_tok + c.cw1h_tok AS miss,
       """ + _ROLE + """ AS role,
       COALESCE(t.root_thread, t.id, c.thread) AS session
FROM calls c LEFT JOIN threads t ON t.tool = c.tool AND t.id = c.thread
WHERE """

_CREATE_TURNS = """
CREATE TEMP TABLE scope_turns AS
SELECT p.tool, p.id, p.thread, p.ts, date(p.ts, 'unixepoch', 'localtime') AS day, p.machine,
       COALESCE(t.root_thread, t.id, p.thread) AS session
FROM prompts p LEFT JOIN threads t ON t.tool = p.tool AND t.id = p.thread
WHERE p.origin = 'human' AND """

_CREATE_EVENTS = """
CREATE TEMP TABLE scope_events AS
SELECT e.tool, e.type, e.n, e.s, COALESCE(t.root_thread, t.id, e.thread) AS session
FROM events e LEFT JOIN threads t ON t.tool = e.tool AND t.id = e.thread
WHERE e.type IN ('skill', 'compaction', 'interrupt', 'tool_error', 'api_error') AND """

_CREATE_AGENTS = """
CREATE TEMP TABLE scope_agents AS
SELECT DISTINCT tool, thread AS id FROM scope_calls WHERE role = 'sub'"""

_CREATE_RUNS = """
CREATE TEMP TABLE scope_runs AS
SELECT t.tool AS tool, t.run AS id FROM scope_agents a CROSS JOIN threads t ON t.tool = a.tool AND t.id = a.id
WHERE t.run IS NOT NULL
UNION
SELECT r.tool, r.id FROM (SELECT *, start_ts AS ts FROM runs) r WHERE """

_CREATE_RATES = """
CREATE TEMP TABLE scope_rates AS
SELECT m.model, p.*
FROM (SELECT DISTINCT model FROM scope_calls WHERE model IS NOT NULL) m
JOIN main.prices p ON p.pattern = """ + prices.MATCH_SQL.format(model="m.model")

# Every definition with the time span [since, until) in which it was in force (DESIGN 5.1).
_CREATE_DEFINITIONS = """
CREATE TEMP TABLE scope_definitions AS
SELECT machine, tool, id, first_seen, last_seen, since, COALESCE(until, 9e999) AS until, mtime, scope, name, model,
       effort, path, current
FROM definitions WHERE (:machine IS NULL OR machine = :machine) AND (:tool IS NULL OR tool = :tool)"""

# Priced calls with their rates in USD per token, all multipliers applied (DESIGN section 6).
_RATED_CALLS = """
SELECT c.*,
       r.input * m_in AS p_in, r.cache_read * m_in AS p_cr, r.cache_write * m_in AS p_cw,
       COALESCE(r.cache_write_1h, r.cache_write) * m_in AS p_cw1h, r.output * m_out AS p_out
FROM (SELECT s.*, x.pattern,
             (CASE WHEN s.speed = 'fast' THEN COALESCE(x.fast_mult, 1) ELSE 1 END)
               * (CASE WHEN s.ctx > x.long_over THEN COALESCE(x.long_in_mult, 1) ELSE 1 END) / 1e6 AS m_in,
             (CASE WHEN s.speed = 'fast' THEN COALESCE(x.fast_mult, 1) ELSE 1 END)
               * (CASE WHEN s.ctx > x.long_over THEN COALESCE(x.long_out_mult, 1) ELSE 1 END) / 1e6 AS m_out
      FROM scope_calls s JOIN scope_rates x ON x.model = s.model
      WHERE s.cost IS NOT NULL) c
JOIN prices r ON r.pattern = c.pattern"""


class _Scope:
    """The calls and turns one report covers, in temporary tables, plus rollups that several reports share."""

    TABLES = ("scope_calls", "scope_turns", "scope_events", "scope_agents", "scope_runs", "scope_rates",
              "scope_definitions")

    def __init__(self, conn: sqlite3.Connection, where: str, params: Mapping[str, Any], calls: str = "") -> None:
        """``calls`` is one more condition, for the calls (``c``) only."""
        self._calls = " AND " + calls if calls else ""
        self.conn = conn
        self.params = dict(params)
        self._where = where
        self._created: set = set()

    def __enter__(self) -> "_Scope":
        self._drop()
        self.conn.execute(_CREATE_CALLS + self.where("c") + self._calls, self.params)
        self.conn.execute(_CREATE_TURNS + self.where("p"), self.params)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._drop()

    def _drop(self) -> None:
        for table in self.TABLES:
            self.conn.execute("DROP TABLE IF EXISTS temp." + table)

    def where(self, alias: str) -> str:
        """The SQL condition that selects rows of this scope from the table named ``alias``."""
        return self._where.format(a=alias)

    def rows(self, sql: str, params: Optional[Mapping[str, Any]] = None) -> List[sqlite3.Row]:
        return self.conn.execute(sql, params or {}).fetchall()

    def _create_once(self, name: str, sql: str, params: Optional[Mapping[str, Any]] = None) -> None:
        if name not in self._created:
            self.conn.execute(sql, params or {})
            self._created.add(name)

    def need_events(self) -> None:
        self._create_once("scope_events", _CREATE_EVENTS + self.where("e"), self.params)

    def need_agents(self) -> None:
        self._create_once("scope_agents", _CREATE_AGENTS)

    def need_runs(self) -> None:
        self.need_agents()
        self._create_once("scope_runs", _CREATE_RUNS + self.where("r"), self.params)

    def need_rates(self) -> None:
        self._create_once("scope_rates", _CREATE_RATES)

    def need_definitions(self) -> None:
        self._create_once("scope_definitions", _CREATE_DEFINITIONS, self.params)

    @cached_property
    def cube(self) -> List[Row]:
        """Call sums per (day, machine, tool, model, effort, role): the base of every additive breakdown."""
        return [_clean_sums(row) for row in self.rows("""
            SELECT day, machine, tool, model, effort, role, COUNT(*) AS calls, SUM(cost) AS cost,
                   SUM(cost IS NULL) AS unpriced_calls, SUM(in_tok) AS in_tok, SUM(cr_tok) AS cr_tok,
                   SUM(cw_tok) AS cw_tok, SUM(cw1h_tok) AS cw1h_tok, SUM(out_tok) AS out_tok,
                   SUM(think_tok) AS think_tok
            FROM scope_calls GROUP BY day, machine, tool, model, effort, role
            ORDER BY day, machine, tool, model, effort, role""")]

    @cached_property
    def prompts(self) -> List[sqlite3.Row]:
        """The human prompts of the scope, without their text."""
        return self.rows("SELECT * FROM scope_turns ORDER BY ts, id")

    @cached_property
    def turn_calls(self) -> Dict[Key, List[sqlite3.Row]]:
        """All calls of each turn, also those outside the range, summed per (thread, model, effort)."""
        pieces: Dict[Key, List[sqlite3.Row]] = defaultdict(list)
        for row in self.rows("""
                SELECT s.tool, s.id, c.thread, c.thread = s.thread AS own_thread, c.model, c.effort,
                       """ + _ROLE + """ AS role, COUNT(*) AS calls, SUM(c.cost) AS cost,
                       SUM(c.cost IS NULL) AS unpriced_calls, SUM(c.out_tok) AS out_tok, MAX(c.ts) AS last_ts
                FROM scope_turns s CROSS JOIN calls c INDEXED BY calls_root_prompt
                  ON c.tool = s.tool AND c.root_prompt = s.id
                LEFT JOIN threads t ON t.tool = c.tool AND t.id = c.thread
                GROUP BY s.tool, s.id, c.thread, c.model, c.effort"""):
            pieces[row["tool"], row["id"]].append(row)
        return pieces

    @cached_property
    def sessions(self) -> Dict[Key, Row]:
        """Facts of the root thread of every session in the scope that has a thread row."""
        rows = self.rows("""
            SELECT t.tool, t.id, t.title, t.cwd, t.branch, t.entry, t.machine
            FROM (SELECT tool, session FROM scope_calls UNION SELECT tool, session FROM scope_turns) s
            CROSS JOIN threads t ON t.tool = s.tool AND t.id = s.session""")
        return {(row["tool"], row["id"]): dict(row, project=_project(row["cwd"])) for row in rows}

    def session_fact(self, tool: str, session: Optional[str], name: str) -> Any:
        """One field of a session's root thread, or None when the store has no such thread."""
        return self.sessions.get((tool, session or ""), {}).get(name)

    @cached_property
    def turns(self) -> List[Row]:
        return _turn_rows(self)

    @cached_property
    def session_rows(self) -> List[Row]:
        return _session_rows(self)

    @cached_property
    def agent_runs(self) -> List[Row]:
        return _agent_runs(self)

    @cached_property
    def workflows(self) -> List[Row]:
        return _workflows(self)


def _range_scope(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str],
                 tool: Optional[str]) -> _Scope:
    return _Scope(conn, _IN_RANGE, {"start": start, "end": end, "machine": machine, "tool": tool})


def day_start(day: datetime.date) -> float:
    """Local midnight at the start of ``day``, as epoch seconds."""
    return time.mktime(day.timetuple())


def period(days: int, now: Optional[float] = None) -> Tuple[float, float]:
    """Return ``(start, end)`` of the last ``days`` local calendar days, today included, up to ``now``."""
    if days < 1:
        raise ValueError("days must be 1 or more")
    end = time.time() if now is None else now
    return day_start(datetime.date.fromtimestamp(end) - datetime.timedelta(days=days - 1)), end


def percentile(values: Iterable[float], fraction: float) -> Optional[float]:
    """The ``fraction`` quantile of ``values``, interpolated linearly. None when there are no values."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * fraction
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def model_matches(requested: str, actual: Optional[str]) -> bool:
    """True when ``actual`` is the requested model id, or has the requested name as a dash-separated part.

    Letter case and a trailing ``[...]``, such as ``[1m]``, are ignored on both sides.
    """
    wanted, found = (re.sub(r"\[[^\]]*\]$", "", name.strip()).lower() for name in (requested, actual or ""))
    return bool(wanted) and "-%s-" % wanted in "-%s-" % found


def is_correction(text: Optional[str]) -> bool:
    """True when a prompt starts with a correction phrase. A weak, English-only signal."""
    return bool(text) and _CORRECTION.match(text.replace("\u2019", "'")) is not None


def _ratio(part: Optional[float], whole: Optional[float]) -> Optional[float]:
    return (part or 0) / whole if whole else None


def _mean(values: Sequence[float]) -> Optional[float]:
    return _ratio(sum(values), len(values))


def _known(values: Iterable[Optional[float]]) -> List[float]:
    return [value for value in values if value is not None]


def _first(values: Iterable[Optional[float]]) -> Optional[float]:
    """The smallest value that is known. A stored call can be without a time."""
    return min(_known(values), default=None)


def _last(values: Iterable[Optional[float]]) -> Optional[float]:
    return max(_known(values), default=None)


def _by_time(ts: Optional[float]) -> Tuple[bool, float]:
    """Sort key for a time. A row without one comes last."""
    return ts is None, ts or 0.0


def _span(start: Optional[float], end: Optional[float]) -> Optional[float]:
    return None if start is None or end is None else end - start


def _project(cwd: Optional[str]) -> Optional[str]:
    parts = [part for part in re.split(r"[\\/]", cwd or "") if part]
    return parts[-1] if parts else None


def _clean_sums(row: Mapping[str, Any]) -> Row:
    result = dict(row)
    result["cost"] = result["cost"] or 0.0
    return result


def _cost(rows: Iterable[Mapping[str, Any]]) -> float:
    return sum((row["cost"] or 0.0 for row in rows), 0.0)


def _fully_priced(rows: Iterable[Row]) -> List[Row]:
    """The turns or agent runs whose cost is known in full. Only these can go into a median or an average."""
    return [row for row in rows if not row["unpriced_calls"]]


def _no_price(row: Mapping[str, Any]) -> bool:
    """True when there are calls and none has a price: the cost is unknown, which is not a cost of zero."""
    return 0 < row["calls"] == row["unpriced_calls"]


def _cost_share(row: Mapping[str, Any], whole: float) -> Optional[float]:
    return None if _no_price(row) else _ratio(row["cost"], whole)


def _cost_split(part: Mapping[str, Any], rest: Mapping[str, Any]) -> Optional[float]:
    """The share of ``part`` in the cost of both. None when one of the two has calls and no price."""
    return None if _no_price(rest) else _cost_share(part, part["cost"] + rest["cost"])


def _by_cost(rows: Iterable[Row]) -> List[Row]:
    return sorted(rows, key=lambda row: -(row["cost"] or 0.0))


def _new_sums() -> Row:
    sums: Row = dict.fromkeys(SUM_FIELDS, 0)
    sums["cost"] = 0.0
    return sums


def _add(total: Row, row: Mapping[str, Any], fields: Sequence[str] = SUM_FIELDS) -> None:
    for name in fields:
        total[name] += row[name] or 0


def _sum(rows: Iterable[Mapping[str, Any]]) -> Row:
    total = _new_sums()
    for row in rows:
        _add(total, row)
    return total


def _group(rows: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> Dict[tuple, Row]:
    groups: Dict[tuple, Row] = defaultdict(_new_sums)
    for row in rows:
        _add(groups[tuple(row[name] for name in fields)], row)
    return groups


def _ctx(sums: Mapping[str, Any]) -> int:
    return sums["in_tok"] + sums["cr_tok"] + sums["cw_tok"] + sums["cw1h_tok"]


def _cache_hit(sums: Mapping[str, Any]) -> Optional[float]:
    return _ratio(sums["cr_tok"], _ctx(sums))


def _sub_share(rows: Iterable[Mapping[str, Any]]) -> Optional[float]:
    rows = list(rows)
    return _cost_split(_sum(row for row in rows if row["role"] == "sub"),
                       _sum(row for row in rows if row["role"] != "sub"))


def _unpriced(rows: Iterable[Mapping[str, Any]]) -> List[Row]:
    """Models without a price, with their number of calls, most calls first."""
    counts: Counter = Counter()
    for row in rows:
        if row["unpriced_calls"]:
            counts[row["model"]] += row["unpriced_calls"]
    return [{"model": model, "calls": calls} for model, calls in counts.most_common()]


def _turn_counts(scope: _Scope, prompts: Iterable[sqlite3.Row], field: str) -> Counter:
    counts: Counter = Counter()
    for prompt in prompts:
        if field in ("day", "machine", "tool"):
            counts[prompt[field]] += 1
        else:
            counts.update({piece[field] for piece in scope.turn_calls.get((prompt["tool"], prompt["id"]), ())})
    return counts


def _breakdown(scope: _Scope, cube: Sequence[Row], prompts: Sequence[sqlite3.Row], field: str) -> List[Row]:
    """Totals per value of one cube field, sorted by cost."""
    groups = {key[0]: sums for key, sums in _group(cube, (field,)).items()}
    turns = _turn_counts(scope, prompts, field)
    if field in ("day", "machine", "tool"):
        for key in turns:
            groups.setdefault(key, _new_sums())
    cost = sum(sums["cost"] for sums in groups.values())
    return _by_cost(dict(sums, key=key, turns=turns[key], share=_cost_share(sums, cost))
                    for key, sums in groups.items())


def _turn_events(scope: _Scope) -> Tuple[Dict[Key, Dict[str, Tuple[int, Optional[float]]]], Dict[Key, str]]:
    """Per turn: event type -> (count, largest n in the turn's own thread), and the last linked pull request."""
    events: Dict[Key, Dict[str, Tuple[int, Optional[float]]]] = defaultdict(dict)
    for row in scope.rows("""
            SELECT s.tool, s.id, e.type, COUNT(*) AS count,
                   MAX(CASE WHEN e.thread = s.thread THEN e.n END) AS largest
            FROM scope_turns s CROSS JOIN events e INDEXED BY events_root ON e.tool = s.tool AND e.root_prompt = s.id
            GROUP BY s.tool, s.id, e.type"""):
        events[row["tool"], row["id"]][row["type"]] = (row["count"], row["largest"])
    linked = scope.rows("""
        SELECT s.tool, s.id, e.s
        FROM scope_turns s CROSS JOIN events e INDEXED BY events_root ON e.tool = s.tool AND e.root_prompt = s.id
        WHERE e.type = 'pr_link' AND e.s IS NOT NULL ORDER BY e.ts, e.id""")
    return events, {(row["tool"], row["id"]): row["s"] for row in linked}


def _next_prompts(scope: _Scope) -> Dict[Key, sqlite3.Row]:
    """Per turn: the next human prompt in the same thread, also when it is outside the range."""
    return {(row["tool"], row["id"]): row for row in scope.rows("""
        SELECT s.tool, s.id, n.ts, n.text
        FROM scope_turns s CROSS JOIN prompts n ON n.tool = s.tool AND n.id = (
            SELECT p.id FROM prompts p INDEXED BY prompts_thread_ts
            WHERE p.tool = s.tool AND p.thread = s.thread AND p.origin = 'human' AND (p.ts, p.id) > (s.ts, s.id)
            ORDER BY p.ts, p.id LIMIT 1)""")}


def _lead(pieces: Iterable[sqlite3.Row]) -> Tuple[Optional[str], Optional[str]]:
    """Model and effort of the main-role calls with the most output tokens."""
    out: Counter = Counter()
    for piece in pieces:
        if piece["role"] == "main":
            out[piece["model"], piece["effort"]] += piece["out_tok"]
    return max(out, key=lambda key: out[key]) if out else (None, None)


def _turn_rows(scope: _Scope) -> List[Row]:
    events, links = _turn_events(scope)
    following = _next_prompts(scope)
    details = scope.rows("""
        SELECT s.*, p.text, p.command, p.flags
        FROM scope_turns s CROSS JOIN prompts p ON p.tool = s.tool AND p.id = s.id ORDER BY s.ts, s.id""")
    return [_turn_row(scope, row, scope.turn_calls.get((row["tool"], row["id"]), []),
                      events.get((row["tool"], row["id"]), {}), links.get((row["tool"], row["id"])),
                      following.get((row["tool"], row["id"]))) for row in details]


def _turn_row(scope: _Scope, prompt: sqlite3.Row, pieces: Sequence[sqlite3.Row],
              events: Mapping[str, Tuple[int, Optional[float]]], link: Optional[str],
              following: Optional[sqlite3.Row]) -> Row:
    main_cost = _cost(piece for piece in pieces if piece["role"] == "main")
    sub_cost = _cost(piece for piece in pieces if piece["role"] == "sub")
    lead_model, lead_effort = _lead(pieces)

    def count(event_type: str) -> int:
        return events.get(event_type, (0, None))[0]

    return {
        "id": prompt["id"], "tool": prompt["tool"], "machine": prompt["machine"], "session": prompt["session"],
        "title": scope.session_fact(prompt["tool"], prompt["session"], "title"),
        "project": scope.session_fact(prompt["tool"], prompt["session"], "project"),
        "ts": prompt["ts"], "day": prompt["day"], "text": prompt["text"], "command": prompt["command"],
        "flags": [flag for flag in (prompt["flags"] or "").split(",") if flag],
        "cost": main_cost + sub_cost, "calls": sum(piece["calls"] for piece in pieces),
        "main_cost": main_cost, "sub_cost": sub_cost,
        "agents": len({piece["thread"] for piece in pieces if piece["role"] == "sub"}),
        "lead_model": lead_model, "lead_effort": lead_effort,
        "duration_s": _turn_duration(prompt, pieces, events),
        "interrupted": count("interrupt") > 0, "tool_errors": count("tool_error"),
        "api_errors": count("api_error"), "denials": count("denial"), "compactions": count("compaction"),
        "pr": link, "maybe_corrected": _corrected(scope, prompt, following),
        "unpriced_calls": sum(piece["unpriced_calls"] for piece in pieces),
    }


def _corrected(scope: _Scope, prompt: sqlite3.Row, following: Optional[sqlite3.Row]) -> bool:
    """True when the next human prompt corrects this turn: soon after the last answer in the prompt's own thread.

    Calls of agents, and calls after that next prompt, are not what the user had seen.
    """
    if following is None or not is_correction(following["text"]):
        return False
    answered = scope.rows("""
        SELECT MAX(ts) AS ts FROM calls INDEXED BY calls_root_prompt
        WHERE tool = :tool AND root_prompt = :id AND thread = :thread AND ts <= :before""", {
            "tool": prompt["tool"], "id": prompt["id"], "thread": prompt["thread"], "before": following["ts"]})[0]["ts"]
    return answered is not None and following["ts"] - answered <= CORRECTION_WINDOW_S


def _turn_duration(prompt: sqlite3.Row, pieces: Iterable[sqlite3.Row],
                   events: Mapping[str, Tuple[int, Optional[float]]]) -> Optional[float]:
    for event_type in ("turn_end", "interrupt"):  # Codex records how long an aborted turn ran
        measured = events.get(event_type, (0, None))[1]
        if measured is not None:
            return measured / 1000.0
    return _span(prompt["ts"], _last(piece["last_ts"] for piece in pieces if piece["own_thread"]))


def _session_rows(scope: _Scope) -> List[Row]:
    scope.need_events()
    pieces: Dict[Key, List[sqlite3.Row]] = defaultdict(list)
    for row in scope.rows("""
            SELECT tool, session, thread, role, model, MAX(machine) AS machine, COUNT(*) AS calls, SUM(cost) AS cost,
                   SUM(cost IS NULL) AS unpriced_calls, SUM(cr_tok) AS cr_tok, SUM(ctx) AS ctx,
                   MAX(ctx) AS ctx_max, MIN(ts) AS first_ts, MAX(ts) AS last_ts
            FROM scope_calls GROUP BY tool, session, thread, role, model"""):
        pieces[row["tool"], row["session"]].append(row)
    turns = Counter((row["tool"], row["session"]) for row in scope.prompts)
    compactions = {(row["tool"], row["session"]): row["count"] for row in scope.rows(
        "SELECT tool, session, COUNT(*) AS count FROM scope_events WHERE type = 'compaction' GROUP BY tool, session")}
    return _by_cost(_session_row(scope, key, rows, turns[key], compactions.get(key, 0))
                    for key, rows in pieces.items())


def _session_row(scope: _Scope, key: Key, pieces: Sequence[sqlite3.Row], turns: int, compactions: int) -> Row:
    tool, session = key
    models: Counter = Counter()
    for piece in pieces:
        models[piece["model"]] += piece["cost"] or 0.0
    main_cost = _cost(piece for piece in pieces if piece["role"] == "main")
    sub_cost = _cost(piece for piece in pieces if piece["role"] == "sub")
    return {
        "id": session, "tool": tool,
        "machine": scope.session_fact(tool, session, "machine")
        or max((piece["machine"] for piece in pieces), default=None),
        "title": scope.session_fact(tool, session, "title"),
        "project": scope.session_fact(tool, session, "project"),
        "entry": scope.session_fact(tool, session, "entry"),
        "first_ts": _first(piece["first_ts"] for piece in pieces),
        "last_ts": _last(piece["last_ts"] for piece in pieces),
        "turns": turns, "calls": sum(piece["calls"] for piece in pieces),
        "cost": main_cost + sub_cost, "main_cost": main_cost, "sub_cost": sub_cost,
        "models": [model for model, _cost in models.most_common(3)],
        "agents": len({piece["thread"] for piece in pieces if piece["role"] == "sub"}),
        "compactions": compactions,
        "cache_hit": _ratio(sum(piece["cr_tok"] for piece in pieces), sum(piece["ctx"] for piece in pieces)),
        "ctx_max": max((piece["ctx_max"] for piece in pieces), default=None),
        "unpriced_calls": sum(piece["unpriced_calls"] for piece in pieces),
    }


def _find_session(conn: sqlite3.Connection, session_id: str) -> Key:
    """Resolve a session id or a unique prefix of one. Raise LookupError otherwise."""
    if not session_id:
        raise LookupError("no session id given")
    found = [(row["tool"], row["id"]) for row in conn.execute("""
        SELECT tool, COALESCE(root_thread, id) AS id FROM threads
        WHERE substr(COALESCE(root_thread, id), 1, length(:id)) = :id
        UNION
        SELECT c.tool, c.thread FROM calls c
        WHERE substr(c.thread, 1, length(:id)) = :id
          AND NOT EXISTS (SELECT 1 FROM threads t WHERE t.tool = c.tool AND t.id = c.thread)
        ORDER BY 1, 2""", {"id": session_id})]
    exact = [key for key in found if key[1] == session_id]
    matches = exact or found
    if not matches:
        raise LookupError("no session with id %r" % session_id)
    if len(matches) > 1:
        raise LookupError("session id %r is ambiguous: %d sessions match" % (session_id, len(matches)))
    return matches[0]


def _agent_runs(scope: _Scope) -> List[Row]:
    """One row per agent thread with calls in the scope. All figures cover the whole thread."""
    scope.need_agents()
    pieces: Dict[Key, List[sqlite3.Row]] = defaultdict(list)
    for row in scope.rows("""
            SELECT a.tool, a.id, c.model, c.effort, COUNT(*) AS calls, SUM(c.cost) AS cost,
                   SUM(c.cost IS NULL) AS unpriced_calls, SUM(""" + _CTX.format(a="c") + """ + c.out_tok) AS tokens,
                   SUM(CASE WHEN c.cost IS NULL THEN """ + _CTX.format(a="c") + """ + c.out_tok ELSE 0 END)
                     AS unpriced_tokens,
                   MIN(c.ts) AS first_ts, MAX(c.ts) AS last_ts
            FROM scope_agents a CROSS JOIN calls c INDEXED BY calls_thread_ts ON c.tool = a.tool AND c.thread = a.id
            GROUP BY a.tool, a.id, c.model, c.effort"""):
        pieces[row["tool"], row["id"]].append(row)
    facts = scope.rows("""
        SELECT t.tool, t.id, t.kind, t.machine, t.label, t.phase, t.root_prompt,
               COALESCE(t.agent_type, s.agent_type) AS agent_type, COALESCE(t.run, s.run) AS run,
               COALESCE(t.root_thread, t.id) AS session,
               s.req_model, s.req_effort, s.background, s.status, s.label AS spawn_label,
               (SELECT """ + _CTX.format(a="c") + """ FROM calls c INDEXED BY calls_thread_ts
                WHERE c.tool = a.tool AND c.thread = a.id
                ORDER BY c.ts IS NULL, c.ts, c.id LIMIT 1) AS first_ctx
        FROM scope_agents a CROSS JOIN threads t ON t.tool = a.tool AND t.id = a.id
        LEFT JOIN spawns s ON s.tool = t.tool AND s.id = COALESCE(
            (SELECT x.id FROM spawns x WHERE x.tool = t.tool AND x.id = t.spawn),
            (SELECT y.id FROM spawns y INDEXED BY spawns_child WHERE y.tool = t.tool AND y.child = t.id
             ORDER BY y.ts IS NULL, y.ts, y.id LIMIT 1))""")
    return _by_cost(_agent_run(scope, row, pieces[row["tool"], row["id"]]) for row in facts)


def _agent_run(scope: _Scope, fact: sqlite3.Row, pieces: Sequence[sqlite3.Row]) -> Row:
    """One agent run. Its lead model and effort are the first of ``models``: what the verdicts compare.

    The lead is the pair with the most cost, not the most calls: a few cheap helper calls must not hide where the
    money went. When the calls without a price hold more tokens than the calls with one, the cost says little, and
    the lead is the pair with the most tokens, then the most calls.
    """
    unpriced = sum(piece["unpriced_tokens"] for piece in pieces)
    priced = sum(piece["tokens"] for piece in pieces) - unpriced

    def rank(piece: sqlite3.Row) -> tuple:
        size = (piece["tokens"], piece["calls"])
        return size if unpriced > priced else (piece["calls"] > piece["unpriced_calls"], piece["cost"] or 0.0) + size

    pieces = sorted(pieces, key=rank, reverse=True)
    first_ts = _first(piece["first_ts"] for piece in pieces)
    status = fact["status"]
    return {
        "id": fact["id"], "tool": fact["tool"], "machine": fact["machine"], "kind": fact["kind"],
        "agent_type": fact["agent_type"], "label": fact["label"] or fact["spawn_label"], "phase": fact["phase"],
        "model": pieces[0]["model"], "effort": pieces[0]["effort"],
        "mixed": len({piece["model"] for piece in pieces if piece["model"] is not None}) > 1,
        "models": [{"model": piece["model"], "effort": piece["effort"], "calls": piece["calls"],
                    "cost": piece["cost"] or 0.0, "unpriced": piece["unpriced_calls"]} for piece in pieces],
        "req_model": fact["req_model"], "req_effort": fact["req_effort"],
        "cost": _cost(pieces),
        "calls": sum(piece["calls"] for piece in pieces),
        "unpriced_calls": sum(piece["unpriced_calls"] for piece in pieces),
        "first_ctx": fact["first_ctx"], "start_ts": first_ts,
        "duration_s": _span(first_ts, _last(piece["last_ts"] for piece in pieces)),
        "background": bool(fact["background"]), "status": status,
        "failed": bool(status) and status.lower() not in SUCCESS_STATUSES,
        "run": fact["run"], "session": fact["session"], "turn": fact["root_prompt"],
        "title": scope.session_fact(fact["tool"], fact["session"], "title"),
        "project": scope.session_fact(fact["tool"], fact["session"], "project"),
    }


def _same_word(wanted: str, actual: Optional[str]) -> bool:
    return wanted.strip().lower() == (actual or "").strip().lower()


def _comparable(wanted: Optional[str], actual: Optional[str]) -> bool:
    """True when a definition or a spawn call names a value, not ``inherit``, and the calls show one."""
    return bool(wanted and actual) and not _same_word("inherit", wanted)


def _requested_mismatch(run: Mapping[str, Any]) -> bool:
    """True when the spawn asked for a model or effort and the calls show another one.

    The model that a spawn of one of ``ALIAS_TOOLS`` asks for is shown and never judged.
    """
    pairs = [(run["req_effort"], run["effort"], _same_word)]
    if run["tool"] not in ALIAS_TOOLS:
        pairs.append((run["req_model"], run["model"], model_matches))
    return any(_comparable(wanted, actual) and not matches(wanted, actual) for wanted, actual, matches in pairs)


def _models_used(runs: Iterable[Row]) -> List[Row]:
    """What runs used, per model and effort. A call counts for its own model, a run once: for its lead model."""
    rows: Dict[tuple, Row] = {}
    for run in runs:
        for part in run["models"]:
            row = rows.setdefault((part["model"], part["effort"]), {
                "model": part["model"], "effort": part["effort"], "runs": 0, "used_in": 0, "mixed": 0, "calls": 0,
                "cost": 0.0, "unpriced_calls": 0})
            row["used_in"] += 1
            row["calls"] += part["calls"]
            row["cost"] += part["cost"]
            row["unpriced_calls"] += part["unpriced"]
        lead = rows[run["model"], run["effort"]]
        lead["runs"] += 1
        lead["mixed"] += run["mixed"]
    return _by_cost(rows.values())


def _unpriced_in(runs: Iterable[Row]) -> List[Row]:
    """The calls without a price of agent runs, as rows for ``_unpriced``."""
    return [{"model": part["model"], "unpriced_calls": part["unpriced"]} for run in runs for part in run["models"]]


def _agent_types(runs: Iterable[Row]) -> List[Row]:
    groups: Dict[tuple, List[Row]] = defaultdict(list)
    for run in runs:
        groups[run["tool"], run["agent_type"]].append(run)
    return _by_cost(
        _agent_type(tool, agent_type, used,
                    [run for run in group if (run["model"], run["effort"]) == (used["model"], used["effort"])])
        for (tool, agent_type), group in groups.items() for used in _models_used(group))


def _agent_type(tool: str, agent_type: Optional[str], used: Row, led: Sequence[Row]) -> Row:
    """One row of ``types``: the calls on one model and effort, and the averages of the runs that it led."""
    priced = _fully_priced(led)
    return dict(
        used, tool=tool, agent_type=agent_type,
        cost_avg=_mean([run["cost"] for run in priced]), unpriced_runs=len(led) - len(priced),
        calls_avg=_mean([run["calls"] for run in led]), first_ctx_avg=_mean([run["first_ctx"] for run in led]),
        first_ctx_p90=percentile([run["first_ctx"] for run in led], 0.9),
        duration_avg_s=_mean([run["duration_s"] for run in led]),
        background=sum(run["background"] for run in led), failed=sum(run["failed"] for run in led),
    )


def _mismatches(runs: Iterable[Row]) -> List[Row]:
    fields = ("tool", "agent_type", "req_model", "model", "req_effort", "effort")
    groups: Dict[tuple, Row] = {}
    for run in runs:
        if _requested_mismatch(run):
            key = tuple(run[name] for name in fields)
            row = groups.setdefault(key, dict(zip(fields, key), runs=0, mixed=0, cost=0.0))
            row["runs"] += 1
            row["mixed"] += run["mixed"]
            row["cost"] += run["cost"]
    return _by_cost(groups.values())


def _workflows(scope: _Scope) -> List[Row]:
    """Workflow runs that started in the scope or have agent calls in it. Cost covers all threads of a run."""
    scope.need_runs()
    spent = {(row["tool"], row["id"]): row for row in scope.rows("""
        SELECT i.tool, i.id, COUNT(DISTINCT t.id) AS agents, SUM(c.cost) AS cost, COUNT(*) AS calls,
               SUM(c.cost IS NULL) AS unpriced_calls, MIN(c.ts) AS first_ts, MAX(c.ts) AS last_ts,
               MAX(t.root_prompt) AS turn, MAX(COALESCE(t.root_thread, t.id)) AS session
        FROM threads t CROSS JOIN scope_runs i ON i.tool = t.tool AND i.id = t.run
        CROSS JOIN calls c INDEXED BY calls_thread_ts ON c.tool = t.tool AND c.thread = t.id
        GROUP BY i.tool, i.id""")}
    spawned = {(row["tool"], row["id"]): row for row in scope.rows("""
        SELECT i.tool, i.id, MIN(s.label) AS label, MIN(p.root_prompt) AS turn
        FROM spawns s CROSS JOIN scope_runs i ON i.tool = s.tool AND i.id = s.run
        LEFT JOIN prompts p ON p.tool = s.tool AND p.id = s.prompt
        WHERE s.kind = 'workflow' GROUP BY i.tool, i.id""")}
    recorded = scope.rows("""
        SELECT i.tool, i.id, r.name, r.status, r.agents, r.duration_ms, r.start_ts,
               COALESCE(t.root_thread, t.id, r.thread) AS session
        FROM scope_runs i LEFT JOIN runs r ON r.tool = i.tool AND r.id = i.id
        LEFT JOIN threads t ON t.tool = r.tool AND t.id = r.thread""")
    return _by_cost(_workflow_row(row, spent.get((row["tool"], row["id"]), {}),
                                  spawned.get((row["tool"], row["id"]), {})) for row in recorded)


def _workflow_row(run: sqlite3.Row, spent: Mapping[str, Any], spawned: Mapping[str, Any]) -> Row:
    """One workflow from its ``runs`` row, its agents' calls and its spawn; each of them can be missing."""
    spent, spawned = dict(spent), dict(spawned)
    duration = None
    if run["duration_ms"] is not None:
        duration = run["duration_ms"] / 1000.0
    elif spent:
        duration = _span(spent["first_ts"], spent["last_ts"])
    return {
        "id": run["id"], "tool": run["tool"], "name": run["name"] or spawned.get("label"), "status": run["status"],
        "agents": spent.get("agents", 0) if run["agents"] is None else run["agents"],
        "cost": spent.get("cost") or 0.0, "calls": spent.get("calls", 0),
        "unpriced_calls": spent.get("unpriced_calls", 0), "duration_s": duration,
        "start_ts": spent.get("first_ts") if run["start_ts"] is None else run["start_ts"],
        "session": run["session"] or spent.get("session"), "turn": spent.get("turn") or spawned.get("turn"),
    }


def _overview(scope: _Scope, now: float, machines: List[Row]) -> Row:
    today = datetime.date.fromtimestamp(now)

    def day(back: int) -> str:
        return (today - datetime.timedelta(days=back)).isoformat()

    def part(first: str, last: str) -> Tuple[List[Row], List[sqlite3.Row]]:
        return ([row for row in scope.cube if first <= row["day"] <= last],
                [row for row in scope.prompts if first <= row["day"] <= last])

    periods = {}
    for name, first, last in (("today", day(0), day(0)), ("yesterday", day(1), day(1)),
                              ("last_7_days", day(6), day(0)), ("last_30_days", day(29), day(0))):
        cube, prompts = part(first, last)
        totals = _sum(cube)
        periods[name] = dict(totals, turns=len(prompts), cache_hit=_cache_hit(totals), sub_share=_sub_share(cube))
    cube, prompts = part(day(0), day(0))
    return {
        "periods": periods, "machines": machines,
        "today": {"by_" + field: _breakdown(scope, cube, prompts, field) for field in ("machine", "tool", "model")},
        "unpriced": _unpriced(part(day(29), day(0))[0]),
    }


def overview(conn: sqlite3.Connection, now: Optional[float] = None, machine: Optional[str] = None,
             tool: Optional[str] = None) -> Row:
    """Totals of recent periods and today's breakdown.

    Keys: ``periods`` (``today``, ``yesterday``, ``last_7_days``, ``last_30_days``: totals plus ``cache_hit`` and
    ``sub_share``), ``machines`` (as in ``health``), ``today`` (``by_machine``, ``by_tool``, ``by_model``, rows as
    in ``summary``), ``unpriced`` (models without a price in the last 30 days).
    """
    start, end = period(30, now)
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _overview(scope, end, _machine_rows(conn, end))


def _summary(scope: _Scope) -> Row:
    result: Row = {"totals": dict(_sum(scope.cube), turns=len(scope.prompts))}
    for field in ("day", "machine", "tool", "model", "role", "effort"):
        result["by_" + field] = _breakdown(scope, scope.cube, scope.prompts, field)
    result["by_day"].sort(key=lambda row: row["key"])
    result["cube"] = scope.cube
    result["unpriced"] = _unpriced(scope.cube)
    return result


def summary(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
            tool: Optional[str] = None) -> Row:
    """Totals and breakdowns of a range.

    Keys: ``totals``; ``by_day``, ``by_machine``, ``by_tool``, ``by_model``, ``by_role``, ``by_effort`` (rows with
    ``key``, the totals and ``share`` of cost, sorted by cost, ``by_day`` by date); ``cube`` (one row per day,
    machine, tool, model, effort and role with ``calls``, ``cost``, ``unpriced_calls`` and the token sums);
    ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _summary(scope)


def _model_rows(scope: _Scope) -> List[Row]:
    fields = ("tool", "model", "effort", "role")
    threads = {tuple(row[name] for name in fields): row["threads"] for row in scope.rows("""
        SELECT tool, model, effort, role, COUNT(DISTINCT thread) AS threads
        FROM scope_calls GROUP BY tool, model, effort, role""")}
    other: Counter = Counter()
    for row in scope.rows("""
            SELECT tool, model, effort, role, req_model, COUNT(*) AS calls FROM scope_calls
            WHERE req_model IS NOT NULL AND req_model <> '' GROUP BY tool, model, effort, role, req_model"""):
        if not model_matches(row["req_model"], row["model"]):
            other[tuple(row[name] for name in fields)] += row["calls"]
    cost = _cost(scope.cube)
    return _by_cost(dict(
        zip(fields, key), **sums, share=_cost_share(sums, cost), ctx_avg=_ratio(_ctx(sums), sums["calls"]),
        out_avg=_ratio(sums["out_tok"], sums["calls"]), cache_hit=_cache_hit(sums),
        think_share=_ratio(sums["think_tok"], sums["out_tok"]), threads=threads[key], req_other=other[key],
    ) for key, sums in _group(scope.cube, fields).items())


def _lead_rows(turns: Iterable[Row]) -> List[Row]:
    groups: Dict[tuple, List[Row]] = defaultdict(list)
    for turn in turns:
        if turn["lead_model"] is not None:
            groups[turn["tool"], turn["lead_model"], turn["lead_effort"]].append(turn)

    def part(group: List[Row], name: str) -> Optional[float]:
        return _ratio(sum(1 for turn in group if turn[name]), len(group))

    def row(key: tuple, group: List[Row]) -> Row:
        priced = _fully_priced(group)
        costs = [turn["cost"] for turn in priced]
        return {
            "tool": key[0], "model": key[1], "effort": key[2], "turns": len(group),
            "cost": _cost(group), "unpriced_turns": len(group) - len(priced),
            "cost_median": percentile(costs, 0.5), "cost_p90": percentile(costs, 0.9),
            "sub_share": _ratio(sum(turn["sub_cost"] for turn in priced), sum(costs)),
            "duration_median_s": percentile(_known(turn["duration_s"] for turn in group), 0.5),
            "interrupted_pct": part(group, "interrupted"), "tool_error_pct": part(group, "tool_errors"),
            "api_error_pct": part(group, "api_errors"), "denial_pct": part(group, "denials"),
            "maybe_corrected_pct": part(group, "maybe_corrected"),
            "pr_turns": sum(1 for turn in group if turn["pr"]),
            "compaction_turns": sum(1 for turn in group if turn["compactions"]),
            "agents_avg": _mean([turn["agents"] for turn in group]),
            "unpriced_calls": sum(turn["unpriced_calls"] for turn in group),
        }

    return _by_cost(row(key, group) for key, group in groups.items())


def _models(scope: _Scope) -> Row:
    return {"rows": _model_rows(scope), "leads": _lead_rows(scope.turns), "unpriced": _unpriced(scope.cube)}


def models(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
           tool: Optional[str] = None) -> Row:
    """What each model and effort level cost, and how the turns it led went.

    Keys: ``rows`` per (``tool``, ``model``, ``effort``, ``role``): the call sums, ``share``, ``ctx_avg``,
    ``out_avg``, ``cache_hit``, ``think_share``, ``threads``, ``req_other`` (calls that asked for another model).
    ``leads`` per (``tool``, lead ``model``, lead ``effort``): ``turns``, ``cost``, ``cost_median``, ``cost_p90``,
    ``sub_share``, ``duration_median_s``, ``interrupted_pct``, ``tool_error_pct``, ``api_error_pct``,
    ``denial_pct``, ``maybe_corrected_pct``, ``pr_turns``, ``compaction_turns``, ``agents_avg``,
    ``unpriced_calls``; turns without main-role calls have no lead and are left out. ``cost_median``, ``cost_p90``
    and ``sub_share`` cover the turns whose calls all have a price; ``unpriced_turns`` counts the others. A
    ``share`` is None when none of the calls has a price. ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _models(scope)


def _turns(scope: _Scope, limit: Optional[int], sort: str) -> Row:
    if sort not in ("cost", "time"):
        raise ValueError("sort must be 'cost' or 'time'")
    rows = _by_cost(scope.turns) if sort == "cost" else sorted(
        scope.turns, key=lambda turn: (_by_time(turn["ts"]), turn["id"]))
    costs = [turn["cost"] for turn in _fully_priced(rows)]
    loose = scope.rows("""
        SELECT model, COUNT(*) AS calls, SUM(cost) AS cost, SUM(cost IS NULL) AS unpriced_calls
        FROM scope_calls WHERE root_prompt IS NULL GROUP BY model""")
    return {
        "rows": rows[:limit],
        "stats": {"turns": len(rows), "unpriced_turns": len(rows) - len(costs), "cost": _cost(rows),
                  "cost_median": percentile(costs, 0.5), "cost_p90": percentile(costs, 0.9),
                  "no_prompt_calls": sum(row["calls"] for row in loose), "no_prompt_cost": _cost(loose)},
        "unpriced": _unpriced([piece for pieces in scope.turn_calls.values() for piece in pieces] + loose),
    }


def turns(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
          tool: Optional[str] = None, limit: Optional[int] = 50, sort: str = "cost") -> Row:
    """Turns whose prompt is in the range; their figures cover the whole turn, also calls after ``end``.

    Options: ``limit`` (None for all), ``sort`` (``cost``, highest first, or ``time``, oldest first).
    Keys: ``rows`` (``id``, ``tool``, ``machine``, ``session``, ``title``, ``project``, ``ts``, ``day``, ``text``,
    ``command``, ``flags``, ``cost``, ``calls``, ``main_cost``, ``sub_cost``, ``agents``, ``lead_model``,
    ``lead_effort``, ``duration_s``, ``interrupted``, ``tool_errors``, ``api_errors``, ``denials``,
    ``compactions``, ``pr``, ``maybe_corrected``, ``unpriced_calls``); ``stats`` over all turns (``turns``,
    ``cost``, ``cost_median``, ``cost_p90``; the last two leave out ``unpriced_turns``, the turns with a call that
    has no price, and are None without any other turn) and over the calls in the range that belong to no turn
    (``no_prompt_calls``, ``no_prompt_cost``); ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _turns(scope, limit, sort)


def sessions(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
             tool: Optional[str] = None, limit: Optional[int] = 50) -> Row:
    """Sessions with calls in the range, by cost. Figures cover the part of a session inside the range.

    Option: ``limit`` (None for all). Keys: ``rows`` (``id``, ``tool``, ``machine``, ``title``, ``project``,
    ``entry``, ``first_ts``, ``last_ts``, ``turns``, ``calls``, ``cost``, ``main_cost``, ``sub_cost``, ``models``,
    ``agents``, ``compactions``, ``cache_hit``, ``ctx_max``, ``unpriced_calls``); ``total`` (number of sessions
    before the limit); ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _sessions(scope, limit)


def _sessions(scope: _Scope, limit: Optional[int]) -> Row:
    return {"rows": scope.session_rows[:limit], "total": len(scope.session_rows), "unpriced": _unpriced(scope.cube)}


def session(conn: sqlite3.Connection, session_id: str) -> Row:
    """One whole session, by id or unique id prefix. Raise LookupError when it is unknown or ambiguous.

    Keys: ``session`` (as a row of ``sessions``), ``turns`` (as rows of ``turns``, oldest first), ``agents`` (as
    ``runs`` of ``agents``, oldest first), ``no_prompt`` (``calls``, ``cost``), ``unpriced``. A turn or an agent
    without a time comes last.
    """
    tool, root = _find_session(conn, session_id)
    with _Scope(conn, _IN_SESSION, {"tool": tool, "session": root}) as scope:
        header = (scope.session_rows or [_session_row(scope, (tool, root), [], len(scope.prompts), 0)])[0]
        listed = _turns(scope, None, "time")
        return {
            "session": header, "turns": listed["rows"],
            "agents": sorted(scope.agent_runs, key=lambda run: _by_time(run["start_ts"])),
            "no_prompt": {"calls": listed["stats"]["no_prompt_calls"], "cost": listed["stats"]["no_prompt_cost"]},
            "unpriced": _unpriced(scope.cube),
        }


def _worktree_branches(scope: _Scope) -> Dict[Tuple[str, str], str]:
    """The folders that had exactly one branch in all stored sessions: (machine, folder) -> that branch.

    Such a folder is a worktree of the branch. Its sessions that have no branch belong to the same task.
    """
    seen: Dict[Tuple[str, str], set] = defaultdict(set)
    for row in scope.rows("SELECT DISTINCT machine, cwd, COALESCE(branch, '') AS branch FROM threads "
                          "WHERE cwd IS NOT NULL AND cwd <> ''"):
        seen[row["machine"], row["cwd"]].add(row["branch"])
    named = {key: branches.difference(DETACHED) for key, branches in seen.items()}
    return {key: next(iter(branches)) for key, branches in named.items()
            if len(branches) == 1 and not branches.intersection(NO_BRANCH)}


def _task_key(scope: _Scope, row: Row,
              worktrees: Mapping[Tuple[str, str], str]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Machine, folder and branch of the task that a session belongs to."""
    cwd = scope.session_fact(row["tool"], row["id"], "cwd") or None
    branch = scope.session_fact(row["tool"], row["id"], "branch") or ""
    if cwd is None:
        return row["machine"], None, None
    if branch in DETACHED:
        branch = worktrees.get((row["machine"], cwd), "")
    return row["machine"], cwd, None if branch in NO_BRANCH else branch


def _pull_requests(scope: _Scope) -> Dict[Key, List[Row]]:
    """The pull request links of every session in the store, oldest first."""
    links: Dict[Key, List[Row]] = defaultdict(list)
    for row in scope.rows("""
            SELECT e.tool, COALESCE(t.root_thread, t.id, e.thread) AS session, e.ts, e.s, e.n
            FROM events e LEFT JOIN threads t ON t.tool = e.tool AND t.id = e.thread
            WHERE e.type = 'pr_link' AND e.s <> '' ORDER BY e.ts, e.id"""):
        links[row["tool"], row["session"]].append(
            {"ts": row["ts"], "url": row["s"], "number": None if row["n"] is None else int(row["n"])})
    return links


def _unique_links(links: Iterable[Row]) -> List[Row]:
    found: Dict[str, Row] = {}
    for link in sorted(links, key=lambda link: _by_time(link["ts"])):
        kept = found.setdefault(link["url"], {"url": link["url"], "number": None})
        if kept["number"] is None:
            kept["number"] = link["number"]
    return list(found.values())


def _tasks(scope: _Scope, limit: Optional[int]) -> Row:
    scope.need_events()
    tasks_: Dict[tuple, List[Row]] = defaultdict(list)
    worktrees = _worktree_branches(scope)
    for row in scope.session_rows:
        tasks_[_task_key(scope, row, worktrees)].append(row)
    pieces: Dict[Key, List[sqlite3.Row]] = defaultdict(list)
    for piece in scope.rows("SELECT tool, session, day, model, SUM(cost) AS cost FROM scope_calls "
                            "GROUP BY tool, session, day, model"):
        pieces[piece["tool"], piece["session"]].append(piece)
    events: Dict[Key, Counter] = defaultdict(Counter)
    for event in scope.rows("SELECT tool, session, type, COUNT(*) AS count FROM scope_events "
                            "GROUP BY tool, session, type"):
        events[event["tool"], event["session"]][event["type"]] = event["count"]
    links = _pull_requests(scope)
    ordered = sorted(tasks_.items(), key=lambda item: -_cost(item[1]))
    folders = _folder_names(tasks_)  # from all tasks, so that a name does not depend on the limit
    totals = ("turns", "calls", "cost", "unpriced_calls")
    return {
        "rows": [_task_row(key, sessions_, folders.get((key[0], key[1])), pieces, events, links)
                 for key, sessions_ in ordered[:limit]],
        "tasks": len(tasks_),
        "total": dict({name: sum(row[name] for row in scope.session_rows) for name in totals},
                      sessions=len(scope.session_rows)),
        "unpriced": _unpriced(scope.cube),
    }


def _folder_names(keys: Iterable[tuple]) -> Dict[Tuple[str, str], Optional[str]]:
    """A short name for each working folder of a machine: (machine, cwd) -> name.

    The name is the last part of the path. Two folders of one machine that end alike get parent parts, as many
    as it takes to tell them apart: worktrees of one repository often end with the same name.
    """
    names: Dict[Tuple[str, str], Optional[str]] = {}
    folders: Dict[str, Dict[str, List[str]]] = defaultdict(dict)
    for machine, cwd, _ in keys:
        if cwd:
            folders[machine][cwd] = [part for part in re.split(r"[\\/]", cwd) if part]
    for machine, paths in folders.items():
        depth = {cwd: 1 for cwd in paths}

        def name(cwd: str) -> str:
            return "/".join(paths[cwd][-depth[cwd]:])

        while True:
            taken = Counter(name(cwd) for cwd in paths)
            alike = [cwd for cwd in paths if taken[name(cwd)] > 1 and depth[cwd] < len(paths[cwd])]
            if not alike:
                break
            for cwd in alike:
                depth[cwd] += 1
        for cwd in paths:
            names[machine, cwd] = name(cwd) or None
    return names


def _task_row(key: tuple, sessions_: Sequence[Row], folder: Optional[str],
              pieces: Mapping[Key, Sequence[sqlite3.Row]], events: Mapping[Key, Counter],
              links: Mapping[Key, Sequence[Row]]) -> Row:
    machine, cwd, branch = key
    keys = [(row["tool"], row["id"]) for row in sessions_]
    models_: Counter = Counter()
    days = set()
    for piece in (piece for session_key in keys for piece in pieces.get(session_key, ())):
        models_[piece["model"]] += piece["cost"] or 0.0
        days.add(piece["day"])

    def count(event_type: str) -> int:
        return sum(events[session_key][event_type] for session_key in keys if session_key in events)

    return dict(
        {name: sum(row[name] for row in sessions_)
         for name in ("turns", "calls", "cost", "main_cost", "sub_cost", "unpriced_calls")},
        machine=machine, cwd=cwd, folder=folder, branch=branch, sessions=len(sessions_),
        first_ts=_first(row["first_ts"] for row in sessions_), last_ts=_last(row["last_ts"] for row in sessions_),
        days=len(days), tools=sorted({row["tool"] for row in sessions_}),
        models=[{"model": model, "cost": cost} for model, cost in models_.most_common(3)],
        prs=_unique_links(link for session_key in keys for link in links.get(session_key, ())),
        interrupted=count("interrupt"), tool_errors=count("tool_error"), api_errors=count("api_error"),
        compactions=count("compaction"),
        top_sessions=[{name: row[name]
                       for name in ("id", "tool", "title", "cost", "unpriced_calls", "turns", "last_ts")}
                      for row in _by_cost(sessions_)[:5]],
    )


def tasks(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
          tool: Optional[str] = None, limit: Optional[int] = 50) -> Row:
    """Sessions with calls in the range, grouped by machine, working folder and git branch of their main thread.

    Sums cover the calls in the range, agents included. Sessions on ``main``, ``master``, ``HEAD`` or no branch
    are grouped by folder only and have ``branch`` None. Sessions without a folder are one task per machine, with
    ``cwd``, ``folder`` and ``branch`` None.

    Option: ``limit`` (None for all). Keys: ``rows``, by cost: ``machine``, ``cwd``, ``folder`` (last part of
    ``cwd``, with parent parts where two folders of one machine end alike), ``branch``, ``sessions``, ``turns``,
    ``calls``, ``cost``, ``main_cost``, ``sub_cost``,
    ``unpriced_calls``, ``first_ts`` and ``last_ts`` (of the calls), ``days`` (number of local days with calls),
    ``tools`` (list), ``models`` (up to 3 by cost: ``model``, ``cost``), ``prs`` (``url``, ``number`` or None; the
    links of the sessions, of any date, each URL once, oldest first, those without a time last),
    ``interrupted``, ``tool_errors``,
    ``api_errors``, ``compactions`` (numbers of events in the range), ``top_sessions`` (up to 5 by cost: ``id``,
    ``tool``, ``title``, ``cost``, ``unpriced_calls``, ``turns``, ``last_ts``).
    ``tasks``: number of tasks before the limit.
    ``total`` over all tasks: ``sessions``, ``turns``, ``calls``, ``cost``, ``unpriced_calls``. ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _tasks(scope, limit)


class _Definitions:
    """The definitions of a scope, by the time in which each was in force."""

    def __init__(self, scope: _Scope) -> None:
        scope.need_definitions()
        self._history: Dict[Tuple[str, str, str], List[sqlite3.Row]] = defaultdict(list)
        for row in scope.rows("SELECT * FROM scope_definitions"):
            self._history[row["machine"], row["tool"], row["id"]].append(row)

    def at(self, machine: str, tool: str, definition: str, ts: float) -> Optional[sqlite3.Row]:
        """The row in force at ``ts``, or None."""
        return next((row for row in self._history.get((machine, tool, definition), ())
                     if row["since"] <= ts < row["until"]), None)

    def shown(self, machine: str, tool: str, definition: str, ts: float) -> Optional[Row]:
        """The row in force at ``ts`` as a report shows it."""
        row = self.at(machine, tool, definition, ts)
        return row and {"model": row["model"], "effort": row["effort"], "path": row["path"], "since": row["since"]}

    def rows(self, ts: float) -> List[Row]:
        """All rows, newest first, with ``in_force`` for the time ``ts``."""
        found = [dict(row, current=bool(row["current"]), in_force=row["since"] <= ts < row["until"])
                 for history in self._history.values() for row in history]
        for row in found:
            if row["until"] == float("inf"):  # still in force
                row["until"] = None
        return sorted(found, key=lambda row: (-row["since"], row["machine"], row["tool"], row["id"]))


def _verdict(defined: Optional[str], requested: Optional[str], actual: Optional[str],
             matches: Callable[[str, Optional[str]], bool]) -> str:
    """Compare what ran with what was defined (DESIGN 8.1). An unknown actual value gives no verdict."""
    if not _comparable(defined, actual):
        return "none"
    if matches(defined, actual):
        return "match"
    return "override" if requested and matches(requested, actual) else "mismatch"


def _routing_agents(runs: Iterable[Row], definitions: _Definitions, end: float) -> List[Row]:
    groups: Dict[tuple, List[Row]] = defaultdict(list)
    for run in runs:
        groups[run["machine"], run["tool"], run["agent_type"] or None].append(run)
    return _by_cost(_routing_agent(key, group, definitions, end) for key, group in groups.items())


def _routing_agent(key: tuple, runs: Sequence[Row], definitions: _Definitions, end: float) -> Row:
    machine, tool, agent_type = key
    definition = "agent:%s" % agent_type if agent_type else ""
    verdicts = {"model": dict.fromkeys(VERDICTS, 0), "effort": dict.fromkeys(VERDICTS, 0)}
    spent = dict.fromkeys(VERDICTS, 0.0)
    requested: Counter = Counter()
    checked = 0
    for run in runs:
        rule = definitions.at(machine, tool, definition, run["start_ts"])
        model = _verdict(rule and rule["model"], run["req_model"], run["model"], model_matches)
        effort = _verdict(rule and rule["effort"], run["req_effort"], run["effort"], _same_word)
        verdicts["model"][model] += 1
        verdicts["effort"][effort] += 1
        checked += model != "none" or effort != "none"
        spent[model] += run["cost"]
        requested[run["req_model"], run["req_effort"]] += 1
    return {
        "machine": machine, "tool": tool, "agent_type": agent_type,
        "defined": definitions.shown(machine, tool, definition, end),
        "runs": len(runs), "checked": checked, "mixed": sum(run["mixed"] for run in runs),
        "calls": sum(run["calls"] for run in runs), "cost": _cost(runs),
        "unpriced_calls": sum(run["unpriced_calls"] for run in runs),
        "model": verdicts["model"], "effort": verdicts["effort"],
        "mismatch_cost": spent["mismatch"], "override_cost": spent["override"],
        "requested": [{"model": model, "effort": effort, "runs": count}
                      for (model, effort), count in requested.most_common()],
        "actual": _models_used(runs),
    }


def _main_verdict(row: Mapping[str, Any]) -> str:
    verdict = _verdict(row["defined"], None, row["model"], model_matches)
    return {"match": "default", "mismatch": "other"}.get(verdict, "none")


def _routing_main(scope: _Scope, definitions: _Definitions, end: float) -> List[Row]:
    scope.need_definitions()
    groups: Dict[Key, List[Row]] = defaultdict(list)
    for row in scope.rows("""
            SELECT c.machine, c.tool, c.day, c.model, c.effort, d.model AS defined, COUNT(*) AS calls,
                   SUM(c.cost) AS cost, SUM(c.cost IS NULL) AS unpriced_calls
            FROM scope_calls c LEFT JOIN scope_definitions d
              ON d.id = :definition AND d.machine = c.machine AND d.tool = c.tool AND d.since <= c.ts AND c.ts < d.until
            WHERE c.role = 'main' GROUP BY c.machine, c.tool, c.day, c.model, c.effort, d.model
            ORDER BY c.day""", {"definition": MAIN_DEFINITION}):
        groups[row["machine"], row["tool"]].append(dict(_clean_sums(row), verdict=_main_verdict(row)))
    return _by_cost(_routing_main_row(key, rows, definitions, end) for key, rows in groups.items())


def _verdict_costs(rows: Iterable[Row]) -> Row:
    costs = {"cost": 0.0, "default_cost": 0.0, "other_cost": 0.0, "none_cost": 0.0}
    for row in rows:
        costs["cost"] += row["cost"]
        costs[row["verdict"] + "_cost"] += row["cost"]
    return costs


def _routing_main_row(key: Key, rows: Sequence[Row], definitions: _Definitions, end: float) -> Row:
    def by(field: str) -> List[Tuple[Any, List[Row]]]:
        parts: Dict[Any, List[Row]] = defaultdict(list)
        for row in rows:
            parts[row[field]].append(row)
        return list(parts.items())

    def sums(part: Iterable[Row]) -> Row:
        counted: Row = {"calls": 0, "cost": 0.0, "unpriced_calls": 0}
        for row in part:
            _add(counted, row, tuple(counted))
        return counted

    def share(part: Iterable[Row]) -> Optional[float]:
        return _cost_share(sums(part), total["cost"])

    total = _verdict_costs(rows)
    by_day = []
    for day, part in by("day"):
        models_: Dict[str, float] = defaultdict(float)
        for row in part:
            models_[row["model"] or "unknown"] += row["cost"]
        by_day.append(dict(_verdict_costs(part), day=day, models=dict(models_)))
    return dict(
        total, machine=key[0], tool=key[1], defined=definitions.shown(key[0], key[1], MAIN_DEFINITION, end),
        calls=sums(rows)["calls"], unpriced_calls=sums(rows)["unpriced_calls"],
        other_share=_cost_split(sums(row for row in rows if row["verdict"] == "other"),
                                sums(row for row in rows if row["verdict"] == "default")),
        by_model=_by_cost(dict(_verdict_costs(part), **sums(part), model=model, share=share(part))
                          for model, part in by("model")),
        by_effort=_by_cost(dict(sums(part), effort=effort, share=share(part)) for effort, part in by("effort")),
        by_day=by_day,
    )


def _routing(scope: _Scope) -> Row:
    start, end = scope.params["start"], scope.params["end"]
    definitions = _Definitions(scope)
    runs = [run for run in scope.agent_runs if start <= run["start_ts"] < end]
    main_calls = [row for row in scope.cube if row["role"] == "main"]
    return {
        "agents": _routing_agents(runs, definitions, end), "main": _routing_main(scope, definitions, end),
        "definitions": definitions.rows(end), "unpriced": _unpriced(main_calls + _unpriced_in(runs)),
    }


def routing(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
            tool: Optional[str] = None) -> Row:
    """Defined against actual model and effort: agent types, and main sessions (DESIGN 8.1, "Routing check").

    Each run and each call is compared with the definition that was in force on its machine when it started.

    Keys: ``agents`` per (``machine``, ``tool``, ``agent_type``; None for runs without a type), by cost, over the
    agent runs that started in the range; figures of a run cover its whole thread: ``defined`` (``model``,
    ``effort``, ``path``, ``since``; the definition in force at the end of the range, or None), ``runs``,
    ``checked`` (runs with a verdict other than ``none`` for the model, the effort or both), ``calls``,
    ``cost``, ``unpriced_calls``, ``model`` and ``effort`` (number of runs per verdict: ``match``,
    ``override`` when the spawn call asked for another value and got it, ``mismatch``, and ``none`` when nothing
    was defined at that time, the definition says ``inherit``, or the transcript does not name the actual value),
    ``mismatch_cost`` and ``override_cost`` (cost of the runs with that model verdict), ``requested`` (``model``,
    ``effort``, ``runs``: what the spawn calls asked for, None for nothing), ``mixed`` (runs that used several
    models; the verdict is that of the lead, as in ``agents``), ``actual`` (``model``,
    ``effort``; ``calls``, ``cost`` and ``unpriced_calls`` of the calls on them, ``used_in``: runs with such calls,
    ``runs``: runs that they led, ``mixed`` of these).

    ``main`` per (``machine``, ``tool``), by cost, over the main-thread calls in the range: ``defined`` (as above,
    the user's default), ``calls``, ``cost``, ``unpriced_calls``, ``default_cost`` (calls on the default model),
    ``other_cost`` (on another model), ``none_cost`` (no default known at that time), ``other_share`` (of
    ``default_cost`` plus ``other_cost``; None when one of the two has calls and no price), ``by_model``
    (``model``, ``calls``, ``cost``, ``unpriced_calls``, ``share``, ``default_cost``, ``other_cost``,
    ``none_cost``), ``by_effort`` (``effort``, ``calls``, ``cost``, ``unpriced_calls``, ``share``),
    ``by_day`` in date order (``day``, ``cost``, ``default_cost``, ``other_cost``, ``none_cost``, ``models``:
    model -> cost, ``unknown`` for calls without a model).

    ``definitions``: all rows of table ``definitions`` for the filters, newest first: ``machine``, ``tool``,
    ``id``, ``scope``, ``name``, ``model``, ``effort``, ``path``, ``since`` and ``until`` (the time in which the row
    was in force; ``until`` is None while it is), ``mtime`` (change time of the file), ``first_seen``,
    ``last_seen``, ``current`` (the last sync reported it), and ``in_force`` (at the end of the range).
    ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _routing(scope)


def _agents(scope: _Scope, limit: Optional[int]) -> Row:
    runs = scope.agent_runs
    return {"types": _agent_types(runs), "mismatch": _mismatches(runs), "runs": runs[:limit],
            "total": len(runs), "workflows": scope.workflows, "unpriced": _unpriced(_unpriced_in(runs))}


def agents(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
           tool: Optional[str] = None, limit: Optional[int] = 50) -> Row:
    """Agent runs with calls in the range. The figures of a run cover its whole thread.

    A run counts once, for its lead ``model`` and ``effort``; its calls count for their own. The lead is the pair that
    cost most, or, when the calls without a price hold more tokens than the others, the pair with the most tokens.

    Option: ``limit`` for ``runs`` (None for all). Keys: ``types`` per (``tool``, ``agent_type``, ``model``,
    ``effort``): ``calls``, ``cost`` and ``unpriced_calls`` of the calls on that model and effort, ``used_in`` (runs
    with such calls), ``runs`` (runs that it led), and over these runs ``mixed`` (how many used several models),
    ``cost_avg`` (of the whole run, without the ``unpriced_runs``, which have a call without a price),
    ``calls_avg``, ``first_ctx_avg``, ``first_ctx_p90``, ``duration_avg_s``, ``background``, ``failed``.
    ``mismatch``: runs that asked for another model or effort than their lead (``tool``, ``agent_type``,
    ``req_model``, ``model``, ``req_effort``, ``effort``, ``runs``, ``mixed``, ``cost``); ``inherit`` asks for
    nothing, and the model that an Antigravity spawn asks for is an alias, which is shown and never judged.
    ``runs``: ``mixed`` (True
    with calls on several models), ``models`` (``model``, ``effort``, ``calls``, ``cost``, ``unpriced`` calls; the
    lead first), ``id``, ``tool``, ``machine``, ``kind``, ``agent_type``, ``label``,
    ``phase``, ``model``, ``effort``, ``req_model``, ``req_effort``, ``cost``, ``calls``, ``unpriced_calls``,
    ``first_ctx``, ``start_ts``, ``duration_s``, ``background``, ``status``, ``failed``, ``run``, ``session``,
    ``turn``, ``title``, ``project``. ``total``: number of runs before the limit. ``workflows``: ``id``, ``tool``,
    ``name``, ``status``, ``agents``, ``cost``, ``calls``, ``unpriced_calls``, ``duration_s``, ``start_ts``,
    ``session``, ``turn``. ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _agents(scope, limit)


def _turn_group(turns: Sequence[Row], all_cost: float) -> Row:
    priced = _fully_priced(turns)
    sums = {name: sum(turn[name] for turn in turns) for name in ("calls", "unpriced_calls")}
    sums["cost"] = _cost(turns)
    return {"turns": len(turns), "unpriced_turns": len(turns) - len(priced), "cost": sums["cost"],
            "unpriced_calls": sums["unpriced_calls"], "share": _cost_share(sums, all_cost),
            "cost_per_turn": _mean([turn["cost"] for turn in priced])}


def _flag_rows(turns: Sequence[Row]) -> List[Row]:
    cost = _cost(turns)
    names = list(PROMPT_FLAGS) + sorted({flag for turn in turns for flag in turn["flags"]} - set(PROMPT_FLAGS))
    return [dict(_turn_group([turn for turn in turns if name in turn["flags"]], cost), key=name,
                 without=_turn_group([turn for turn in turns if name not in turn["flags"]], cost)) for name in names]


def _command_rows(turns: Iterable[Row]) -> List[Row]:
    groups: Dict[str, List[Row]] = defaultdict(list)
    for turn in turns:
        if turn["command"]:
            groups[turn["command"]].append(turn)
    return _by_cost({"key": name, "turns": len(group), "cost": _cost(group),
                     "unpriced_calls": sum(turn["unpriced_calls"] for turn in group)}
                    for name, group in groups.items())


def _skill_rows(scope: _Scope) -> List[Row]:
    groups: Dict[str, Row] = defaultdict(lambda: {"uses": 0, "calls": 0, "cost": 0.0, "unpriced_calls": 0})
    for row in scope.rows("""
            SELECT s, COUNT(*) AS uses FROM scope_events
            WHERE type = 'skill' AND s IS NOT NULL AND s <> '' GROUP BY s"""):
        groups[row["s"]]["uses"] = row["uses"]
    for row in scope.rows("""
            SELECT skill, COUNT(*) AS calls, SUM(cost) AS cost, SUM(cost IS NULL) AS unpriced_calls FROM scope_calls
            WHERE skill IS NOT NULL AND skill <> '' GROUP BY skill"""):
        groups[row["skill"]].update(calls=row["calls"], cost=row["cost"] or 0.0, unpriced_calls=row["unpriced_calls"])
    return _by_cost(dict(group, key=name) for name, group in groups.items())


def _entry_rows(sessions_: Iterable[Row]) -> List[Row]:
    groups: Dict[tuple, Row] = {}
    for row in sessions_:
        key = (row["tool"], row["entry"])
        group = groups.setdefault(key, {"tool": key[0], "entry": key[1], "sessions": 0, "calls": 0, "cost": 0.0,
                                        "unpriced_calls": 0})
        group["sessions"] += 1
        _add(group, row, ("calls", "cost", "unpriced_calls"))
    return _by_cost(groups.values())


def _features(scope: _Scope) -> Row:
    scope.need_events()
    cost = _cost(scope.cube)
    fast = scope.rows("SELECT COUNT(*) AS calls, SUM(cost) AS cost, COUNT(*) - COUNT(cost) AS unpriced_calls "
                      "FROM scope_calls WHERE speed = 'fast'")[0]
    return {
        "flags": _flag_rows(scope.turns),
        "workflows": {"runs": len(scope.workflows), "agents": sum(run["agents"] for run in scope.workflows),
                      "cost": _cost(scope.workflows),
                      "unpriced_calls": sum(run["unpriced_calls"] for run in scope.workflows)},
        "skills": _skill_rows(scope), "commands": _command_rows(scope.turns),
        "effort": _by_cost({"tool": key[0], "effort": key[1], "calls": sums["calls"], "cost": sums["cost"],
                            "unpriced_calls": sums["unpriced_calls"], "share": _cost_share(sums, cost)}
                           for key, sums in _group(scope.cube, ("tool", "effort")).items()),
        "fast": _clean_sums(fast),
        "compactions": [dict(row) for row in scope.rows("""
            SELECT s AS trigger, COUNT(*) AS count, AVG(n) AS n_avg FROM scope_events
            WHERE type = 'compaction' GROUP BY s ORDER BY count DESC, s""")],
        "spawns": [dict(row) for row in scope.rows("""
            SELECT x.tool, x.kind, COUNT(*) AS count, SUM(COALESCE(x.background, 0) <> 0) AS background
            FROM spawns x WHERE """ + scope.where("x") + " GROUP BY x.tool, x.kind ORDER BY count DESC", scope.params)],
        "entries": _entry_rows(scope.session_rows),
        "sub_share": _sub_share(scope.cube), "unpriced": _unpriced(scope.cube),
    }


def features(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
             tool: Optional[str] = None) -> Row:
    """What features of the tools cost.

    Keys: ``flags`` per prompt flag (``key``, ``turns``, ``cost``, ``unpriced_calls``, ``share`` of the cost of all
    turns, ``cost_per_turn`` of the turns whose calls all have a price, ``unpriced_turns``: the others, and
    ``without`` with the same for turns without the flag); ``workflows`` (``runs``, ``agents``, ``cost``,
    ``unpriced_calls``); ``skills`` (``key``, ``uses``, ``calls``, ``cost``, ``unpriced_calls``); ``commands``
    (``key``, ``turns``, ``cost``, ``unpriced_calls``); ``effort`` (``tool``, ``effort``, ``calls``, ``cost``,
    ``unpriced_calls``, ``share``); ``fast`` (``calls``, ``cost``, ``unpriced_calls``);
    ``compactions`` (``trigger``, ``count``, ``n_avg``); ``spawns`` (``tool``, ``kind``, ``count``,
    ``background``); ``entries`` (``tool``, ``entry``, ``sessions``, ``calls``, ``cost``, ``unpriced_calls``);
    ``sub_share``; ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _features(scope)


def _cache_rows(scope: _Scope) -> Row:
    def by(field: str) -> List[Row]:
        return _by_cost({"key": key[0], "cache_hit": _cache_hit(sums), "ctx_tok": _ctx(sums), "cr_tok": sums["cr_tok"],
                         "cost": sums["cost"]} for key, sums in _group(scope.cube, (field,)).items())

    return {"overall": _cache_hit(_sum(scope.cube)), "by_tool": by("tool"), "by_machine": by("machine"),
            "by_role": by("role")}


def _cost_by_class(scope: _Scope) -> Row:
    classes = ("input", "cache_read", "cache_write", "output")
    rows = [dict(row) for row in scope.rows("""
        SELECT tool AS key, SUM(in_tok * p_in) AS input, SUM(cr_tok * p_cr) AS cache_read,
               SUM(cw_tok * p_cw + cw1h_tok * p_cw1h) AS cache_write, SUM(out_tok * p_out) AS output
        FROM (""" + _RATED_CALLS + ") GROUP BY tool ORDER BY tool")]
    for row in rows:
        row["total"] = sum(row[name] for name in classes)
    return {"by_tool": rows, "total": {name: sum((row[name] for row in rows), 0.0) for name in classes + ("total",)}}


def _rebuild_cause(row: sqlite3.Row) -> str:
    if row["compacted"]:
        return "compaction"
    if row["prev_model"] != row["model"]:
        return "model_change"
    idle = row["ts"] - row["prev_ts"]
    if idle > 3600:
        return "idle_over_1h"
    return "idle_over_5m" if idle > 300 else "other"


def _rebuilds(scope: _Scope) -> Row:
    rows = scope.rows("""
        WITH big AS (SELECT * FROM scope_calls WHERE miss >= :min AND miss * 2 >= ctx),
        rated AS (SELECT tool, id, in_tok * (p_in - p_cr) + cw_tok * (p_cw - p_cr) + cw1h_tok * (p_cw1h - p_cr)
                         AS extra_cost
                  FROM (""" + _RATED_CALLS + """) WHERE miss >= :min AND miss * 2 >= ctx)
        SELECT b.tool, b.id, b.ts, b.model, b.machine, b.session, b.miss,
               MIN(b.miss, """ + _CTX.format(a="p") + """ - b.cr_tok) AS lost, p.ts AS prev_ts, p.model AS prev_model,
               x.extra_cost,
               EXISTS (SELECT 1 FROM events e INDEXED BY events_thread_ts WHERE e.tool = b.tool AND e.thread = b.thread
                       AND e.type = 'compaction' AND e.ts >= p.ts AND e.ts <= b.ts) AS compacted
        FROM big b CROSS JOIN calls p ON p.tool = b.tool AND p.id = (
            SELECT q.id FROM calls q INDEXED BY calls_thread_ts
            WHERE q.tool = b.tool AND q.thread = b.thread AND (q.ts, q.id) < (b.ts, b.id)
            ORDER BY q.ts DESC, q.id DESC LIMIT 1)
        LEFT JOIN rated x ON x.tool = b.tool AND x.id = b.id""", {"min": REBUILD_MIN_TOKENS})
    causes = {name: {"cause": name, "events": 0, "tokens": 0, "extra_cost": 0.0, "unpriced": 0}
              for name in REBUILD_CAUSES}
    found = []
    for row in rows:
        if row["lost"] < REBUILD_MIN_TOKENS:  # most of it is new text, which no cache could hold
            continue
        cause = _rebuild_cause(row)
        extra = None if row["extra_cost"] is None else row["extra_cost"] * row["lost"] / row["miss"]
        causes[cause]["events"] += 1
        causes[cause]["tokens"] += row["lost"]
        causes[cause]["extra_cost"] += extra or 0.0
        causes[cause]["unpriced"] += extra is None
        found.append({"ts": row["ts"], "tool": row["tool"], "machine": row["machine"], "session": row["session"],
                      "title": scope.session_fact(row["tool"], row["session"], "title"), "model": row["model"],
                      "cause": cause, "tokens": row["lost"], "extra_cost": extra})
    found.sort(key=lambda item: (-(item["extra_cost"] or 0.0), -item["tokens"]))
    return {"causes": list(causes.values()), "largest": found[:20]}


def _context(scope: _Scope) -> Row:
    limits = [limit for _name, limit in CONTEXT_BUCKETS if limit is not None]
    case = " ".join("WHEN ctx < %d THEN %d" % (limit, index) for index, limit in enumerate(limits))
    found = {row["bucket"]: row for row in scope.rows(
        "SELECT CASE %s ELSE %d END AS bucket, COUNT(*) AS calls, SUM(cost) AS cost, SUM(cost IS NULL) "
        "AS unpriced_calls FROM scope_calls GROUP BY bucket"
        % (case, len(limits)))}
    cost = _cost(found.values())
    buckets = []
    for index, (name, _limit) in enumerate(CONTEXT_BUCKETS):
        sums = _clean_sums(found[index]) if index in found else {"calls": 0, "cost": 0.0, "unpriced_calls": 0}
        buckets.append({"key": name, "calls": sums["calls"], "cost": sums["cost"],
                        "unpriced_calls": sums["unpriced_calls"], "share": _cost_share(sums, cost)})
    averages = [{"tool": key[0], "role": key[1], "calls": sums["calls"], "ctx_avg": _ratio(_ctx(sums), sums["calls"])}
                for key, sums in sorted(_group(scope.cube, ("tool", "role")).items())]
    return {"buckets": buckets, "ctx_avg": averages}


def _top_calls(scope: _Scope) -> List[Row]:
    rows = scope.rows("""
        SELECT id, tool, machine, ts, model, effort, role, speed, session, cost, ctx, miss, out_tok
        FROM scope_calls WHERE cost IS NOT NULL ORDER BY cost DESC, ts LIMIT 20""")
    return [dict(row, title=scope.session_fact(row["tool"], row["session"], "title")) for row in rows]


def _first_request_main(scope: _Scope) -> List[Row]:
    sizes: Dict[Tuple[str, str, str], List[int]] = defaultdict(list)
    for row in scope.rows("""
            SELECT machine, tool, session, ctx FROM scope_calls WHERE (tool, id) IN (
              SELECT m.tool, (SELECT c.id FROM calls c INDEXED BY calls_thread_ts
                              WHERE c.tool = m.tool AND c.thread = m.thread
                              ORDER BY c.ts IS NULL, c.ts, c.id LIMIT 1)
              FROM (SELECT DISTINCT tool, thread FROM scope_calls WHERE role = 'main') m)"""):
        entry = scope.session_fact(row["tool"], row["session"], "entry")
        sizes[row["machine"], row["tool"], entry or ""].append(row["ctx"])
    return [{"machine": machine, "tool": tool, "entry": entry or None, "sessions": len(found),
             "median": percentile(found, 0.5), "p90": percentile(found, 0.9)}
            for (machine, tool, entry), found in sorted(sizes.items())]


def _efficiency(scope: _Scope) -> Row:
    scope.need_rates()
    first = [run["first_ctx"] for run in scope.agent_runs]
    thinking = [{"tool": key[0], "model": key[1], "calls": sums["calls"], "out_tok": sums["out_tok"],
                 "think_tok": sums["think_tok"], "think_share": _ratio(sums["think_tok"], sums["out_tok"])}
                for key, sums in _group(scope.cube, ("tool", "model")).items()]
    return {
        "cache": _cache_rows(scope), "cost_by_class": _cost_by_class(scope), "rebuilds": _rebuilds(scope),
        "context": _context(scope),
        "first_request": {"runs": len(first), "median": percentile(first, 0.5), "p90": percentile(first, 0.9)},
        "first_request_main": _first_request_main(scope),
        "thinking": sorted(thinking, key=lambda row: -row["out_tok"]), "top_calls": _top_calls(scope),
        "unpriced": _unpriced(scope.cube),
    }


def efficiency(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
               tool: Optional[str] = None) -> Row:
    """Where spend goes: cache use, rebuilds, context sizes.

    Keys: ``cache`` (``overall``; ``by_tool``, ``by_machine``, ``by_role`` with ``key``, ``cache_hit``, ``ctx_tok``,
    ``cr_tok``, ``cost``); ``cost_by_class`` (``total`` and ``by_tool`` with ``input``, ``cache_read``,
    ``cache_write``, ``output``, ``total``, over priced calls); ``rebuilds`` (``causes``: ``cause``, ``events``,
    ``tokens``, ``extra_cost``, ``unpriced``: the rebuilds whose call has no price, which are not in the extra cost;
    ``largest``: the 20 with the highest extra cost); ``context`` (``buckets``:
    ``key``, ``calls``, ``cost``, ``unpriced_calls``, ``share``; ``ctx_avg`` per ``tool`` and ``role``);
    ``first_request`` of agent runs (``runs``, ``median``, ``p90``); ``first_request_main`` of main sessions per
    ``machine``, ``tool`` and ``entry`` (``sessions``, ``median``, ``p90``; only sessions whose first call is in the
    range count); ``thinking`` per ``tool`` and ``model``; ``top_calls`` (20); ``unpriced``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return _efficiency(scope)


def _machine_rows(conn: sqlite3.Connection, now: float) -> List[Row]:
    rows = conn.execute("""
        SELECT name, kind, target, last_ok_at, last_try_at, last_status, collector, py, last_full_at, notes
        FROM machines ORDER BY kind <> 'local', name""").fetchall()
    return [dict(row, age_s=None if row["last_ok_at"] is None else max(0.0, now - row["last_ok_at"]),
                 notes=_note_list(row["notes"])) for row in rows]


def _note_list(stored: Optional[str]) -> List[str]:
    try:
        notes = json.loads(stored or "[]")
    except ValueError:
        return []
    return [note for note in notes if isinstance(note, str)] if isinstance(notes, list) else []


def _scan_calls(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    """Sums over the whole store, fine enough for every figure of ``health``, in one pass."""
    return conn.execute("""
        SELECT tool, thread, machine, model, root_prompt IS NULL AS no_prompt, COUNT(*) AS calls, SUM(cost) AS cost,
               SUM(cost IS NULL) AS unpriced_calls,
               SUM(CASE WHEN cost IS NULL THEN in_tok + cr_tok + cw_tok + cw1h_tok + out_tok ELSE 0 END)
                 AS unpriced_tokens
        FROM calls GROUP BY tool, thread, machine, model, no_prompt""").fetchall()


def _file_rows(conn: sqlite3.Connection) -> List[Row]:
    groups: Dict[Key, Row] = {}
    # A file that could not be read counts as that until a read of every file no longer finds it. The files of a
    # machine that is no longer in the config are never read again, so nothing says that they are still unread.
    for row in conn.execute("""
            SELECT f.machine, f.tool, COUNT(*) AS files, SUM(f.lines) AS lines, SUM(f.bad_lines) AS bad_lines,
                   CASE WHEN m.name IS NOT NULL AND (f.seen_at IS NULL OR f.seen_at >= ifnull(m.last_full_at, 0))
                        THEN f.skipped END AS skipped
            FROM files f LEFT JOIN machines m ON m.name = f.machine
            GROUP BY f.machine, f.tool, 6 ORDER BY f.machine, f.tool"""):
        group = groups.setdefault((row["machine"], row["tool"]), {
            "machine": row["machine"], "tool": row["tool"], "files": 0, "lines": 0, "bad_lines": 0, "skipped": {}})
        _add(group, row, ("files", "lines", "bad_lines"))
        if row["skipped"]:
            group["skipped"][row["skipped"]] = row["files"]
    return list(groups.values())


def format_changes(conn: sqlite3.Connection, now: Optional[float] = None) -> List[Row]:
    """Signs that a tool writes its transcripts in a new way that the collector cannot read (DESIGN 8.1).

    One row per ``machine`` and ``tool``: ``files`` (transcripts that changed in the last two days and are long enough
    to hold a call), ``calls`` (since a day before that) and ``empty`` (those without input or without output tokens).
    """
    now = time.time() if now is None else now
    since = now - DRIFT_WINDOW_S
    files = {(row["machine"], row["tool"]): row["files"] for row in conn.execute(
        "SELECT machine, tool, COUNT(*) AS files FROM files WHERE mtime >= ? AND lines >= ? AND skipped IS NULL "
        "GROUP BY machine, tool", (since, DRIFT_MIN_LINES))}
    # A call from a mirror folder counts for the machine that has the folder: its files do too.
    calls = {(row["machine"], row["tool"]): row for row in conn.execute("""
        SELECT CASE WHEN mirror IS NULL THEN machine ELSE substr(mirror, 1, instr(mirror, ':') - 1) END AS machine,
               tool, COUNT(*) AS calls, SUM(out_tok = 0 OR """ + _CTX.format(a="calls") + """ = 0) AS empty
        FROM calls WHERE ts >= ? GROUP BY 1, 2""", (since - DAY_S,))}
    found = []
    for key in sorted(set(files) | set(calls)):
        row = calls.get(key)
        count, empty = (row["calls"], row["empty"]) if row else (0, 0)
        if (not count and files[key] >= DRIFT_MIN_FILES) or (count >= DRIFT_MIN_CALLS and empty * 2 >= count):
            found.append({"machine": key[0], "tool": key[1], "files": files.get(key, 0), "calls": count,
                          "empty": empty})
    return found


def _definition_counts(conn: sqlite3.Connection) -> List[Row]:
    return [dict(row) for row in conn.execute("""
        SELECT u.machine, u.tool, (SELECT COUNT(*) FROM definitions d WHERE d.machine = u.machine AND d.tool = u.tool
                                   AND d.current = 1) AS count
        FROM (SELECT machine, tool FROM definitions UNION SELECT machine, tool FROM files WHERE tool IN (?, ?)) u
        ORDER BY u.machine, u.tool""", DEFINITION_TOOLS)]


def _sum_by(rows: Iterable[sqlite3.Row], key: str, fields: Sequence[str]) -> List[Row]:
    groups: Dict[Any, Row] = {}
    for row in rows:
        _add(groups.setdefault(row[key], dict.fromkeys(fields, 0)), row, fields)
    return [dict(sums, key=name) for name, sums in groups.items()]


def _cost_check(conn: sqlite3.Connection, scan: Iterable[sqlite3.Row]) -> Row:
    """Stored cost divided by the cost Claude Code reported, per session."""
    roots = {row["id"]: row["root"] for row in conn.execute(
        "SELECT id, COALESCE(root_thread, id) AS root FROM threads WHERE tool = 'claude'")}
    main: Dict[str, float] = defaultdict(float)
    whole: Dict[str, float] = defaultdict(float)
    unpriced = set()  # threads and sessions whose stored cost is not complete
    for row in scan:
        if row["tool"] == "claude":
            root = roots.get(row["thread"], row["thread"])
            main[row["thread"]] += row["cost"] or 0.0
            whole[root] += row["cost"] or 0.0
            if row["unpriced_calls"]:
                unpriced.update((("main", row["thread"]), ("whole", root)))
    reported = {row["id"]: row["reported_cost"] for row in conn.execute("""
        SELECT id, reported_cost FROM threads WHERE tool = 'claude' AND kind = 'main' AND reported_cost > 0""")
        if row["id"] in whole}

    def ratios(scope: str, stored: Mapping[str, float]) -> Row:
        values = [stored.get(thread, 0.0) / cost for thread, cost in reported.items()
                  if (scope, thread) not in unpriced]
        return {"n": len(values), "unpriced": len(reported) - len(values), "median": percentile(values, 0.5),
                "p10": percentile(values, 0.1), "p90": percentile(values, 0.9)}

    return {"session": ratios("whole", whole), "main": ratios("main", main)}


def _store_facts(conn: sqlite3.Connection) -> Row:
    schema = conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    return {
        "rows": {table: conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in STORE_TABLES},
        "schema": schema["value"] if schema else None,
        "prices_as_of": conn.execute("SELECT MAX(as_of) FROM prices").fetchone()[0],
    }


def _health(conn: sqlite3.Connection, now: float, scan: Sequence[sqlite3.Row]) -> Row:
    loose = [row for row in scan if row["no_prompt"]]
    loose_sums = {name: sum(row[name] for row in loose) for name in ("calls", "unpriced_calls")}
    loose_sums["cost"] = _cost(loose)
    unpriced = _sum_by((row for row in scan if row["unpriced_calls"]), "model", ("unpriced_calls", "unpriced_tokens"))
    mirrors = _sum_by((row for row in scan if row["machine"].startswith("mirror:")), "machine", ("calls", "cost"))
    return {
        "machines": _machine_rows(conn, now), "format_changes": format_changes(conn, now),
        "files": _file_rows(conn), "definitions": _definition_counts(conn),
        "unpriced": [{"model": row["key"], "calls": row["unpriced_calls"], "tokens": row["unpriced_tokens"]}
                     for row in sorted(unpriced, key=lambda row: -row["unpriced_calls"])],
        "mirrors": [{"name": row["key"], "calls": row["calls"], "cost": row["cost"]} for row in _by_cost(mirrors)],
        "no_prompt": {"calls": loose_sums["calls"], "cost": loose_sums["cost"],
                      "share": _cost_share(loose_sums, _cost(scan))},
        "no_time": dict(conn.execute(
            "SELECT COUNT(*) AS calls, ifnull(SUM(cost), 0.0) AS cost FROM calls WHERE ts IS NULL").fetchone()),
        "stubs": conn.execute("SELECT COUNT(*) FROM threads WHERE stub = 1").fetchone()[0],
        "unfinished_sync": sync.unfinished(conn),
        "cost_check": _cost_check(conn, scan), "store": _store_facts(conn),
    }


def health(conn: sqlite3.Connection, now: Optional[float] = None) -> Row:
    """State of the data in the whole store.

    Keys: ``machines`` (``name``, ``kind``, ``target``, ``last_ok_at``, ``last_try_at``, ``last_status``, ``age_s``,
    ``collector``, ``py``, ``last_full_at``, ``notes``: what the last complete sync could not read); ``format_changes``
    (the rows of that function); ``files`` per
    (``machine``, ``tool``): ``files``, ``lines``, ``bad_lines``, ``skipped`` (reason -> count of files that are
    still unread; empty for a machine that is no longer in the config); ``no_time`` (``calls``, ``cost`` of
    the calls without a time, which no range report holds);
    ``unfinished_sync`` (True when the last sync stored records and did not get to their costs); ``definitions``
    (``machine``, ``tool``, ``count`` of current definitions; a row with 0 for a machine that has transcripts of
    Claude Code or Codex and no definition); ``unpriced`` (``model``, ``calls``, ``tokens``); ``mirrors`` (``name``,
    ``calls``, ``cost``) for mirror folders that match no machine; ``no_prompt`` (``calls``, ``cost``, ``share`` of
    all cost); ``stubs``; ``cost_check`` (stored cost divided by
    the cost Claude Code reported, for the whole ``session`` and for its ``main`` thread alone: ``n``, ``median``,
    ``p10``, ``p90``, and ``unpriced``: how many were left out because a call has no price); ``store``
    (``rows`` per table, ``schema``, ``prices_as_of``).
    """
    return _health(conn, time.time() if now is None else now, _scan_calls(conn))


def dashboard(conn: sqlite3.Connection, days: int = 7, machine: Optional[str] = None, tool: Optional[str] = None,
              now: Optional[float] = None) -> Row:
    """Everything the dashboard page shows.

    Keys: ``meta`` (``generated_at``, ``days``, ``start``, ``end``, ``machine``, ``tool``, ``machines_available``,
    ``tools_available``, ``tz``, ``version``) and ``overview``, ``summary``, ``models``, ``turns`` (100 rows),
    ``sessions`` (100 rows), ``tasks`` (50 rows), ``agents``, ``routing``, ``features``, ``efficiency``, ``health``:
    each the dict of that report, and ``plan`` (as in ``plan_limits``; it does not depend on the range or the machine).
    """
    start, end = period(days, now)
    scan = _scan_calls(conn)
    state = _health(conn, end, scan)
    with _range_scope(conn, start, end, machine, tool) as scope:
        # The overview needs 30 days; a longer or equal range already holds them.
        recent = _overview(scope, end, state["machines"]) if days >= 30 else None
        data = {
            "summary": _summary(scope), "models": _models(scope), "turns": _turns(scope, 100, "cost"),
            "sessions": _sessions(scope, 100), "agents": _agents(scope, 50), "features": _features(scope),
            "efficiency": _efficiency(scope), "tasks": _tasks(scope, 50), "routing": _routing(scope), "health": state,
        }
    data["plan"] = plan_limits(conn, end, tool)
    data["overview"] = recent if recent is not None else overview(conn, end, machine, tool)
    data["meta"] = {
        "generated_at": end, "days": days, "start": start, "end": end, "machine": machine, "tool": tool,
        "machines_available": sorted({row["machine"] for row in scan}),
        "tools_available": sorted({row["tool"] for row in scan}),
        "tz": time.tzname[max(0, time.localtime(end).tm_isdst)], "version": __version__,
    }
    return data


USERS_LISTED = 5


def plan_limits(conn: sqlite3.Connection, now: Optional[float] = None, tool: Optional[str] = None) -> Row:
    """``plan.plan`` with ``users`` in each row of ``limits``: what cost most in its window.

    ``users`` has ``sessions`` (``id``, ``title``, ``project``, ``machine``), ``tasks`` (``folder``, ``branch``,
    ``machine``) and ``agents`` (``agent_type``), each up to 5 rows by cost with ``cost`` and ``share`` of the window.
    """
    data = plan.plan(conn, now, tool)
    for row in data["limits"]:
        row["users"] = _limit_users(conn, row)
    return data


def _limit_users(conn: sqlite3.Connection, limit: Row) -> Row:
    condition, families = plan.model_filter(limit["scope"], "c.model")
    params = dict(families, start=limit["start"], end=limit["resets_at"], machine=None, tool=limit["tool"])

    def top(rows: Iterable[Mapping[str, Any]], *names: str) -> List[Row]:
        return [dict({name: row[name] for name in names}, cost=row["cost"], share=_ratio(row["cost"], limit["cost"]))
                for row in rows if row["cost"]][:USERS_LISTED]

    with _Scope(conn, _IN_RANGE, params, condition) as scope:
        return {
            "sessions": top(scope.session_rows, "id", "title", "project", "machine"),
            "tasks": top(_tasks(scope, USERS_LISTED)["rows"], "folder", "branch", "machine"),
            "agents": top(scope.rows("SELECT t.agent_type, SUM(c.cost) AS cost FROM scope_calls c JOIN threads t "
                                     "ON t.tool = c.tool AND t.id = c.thread WHERE c.role = 'sub' "
                                     "GROUP BY t.agent_type ORDER BY 2 DESC"), "agent_type"),
        }


def call_rows(conn: sqlite3.Connection, start: float, end: float, machine: Optional[str] = None,
              tool: Optional[str] = None) -> Row:
    """Every call in the range, oldest first, for export.

    Keys: ``rows``: the columns of table ``calls`` plus ``day``, ``role`` and ``session``.
    """
    with _range_scope(conn, start, end, machine, tool) as scope:
        return {"rows": [dict(row) for row in scope.rows("""
            SELECT s.day, s.role, s.session, c.*
            FROM scope_calls s CROSS JOIN calls c ON c.tool = s.tool AND c.id = s.id ORDER BY s.ts, s.id""")]}


def price_table(conn: sqlite3.Connection) -> Row:
    """The prices in use. Keys: ``prices``: one row per pattern with the columns of table ``prices``."""
    return {"prices": [dict(row) for row in conn.execute("SELECT * FROM prices ORDER BY pattern")]}


REPORTS: Dict[str, Callable[..., Row]] = {
    "summary": summary, "models": models, "turns": turns, "sessions": sessions, "agents": agents,
    "features": features, "efficiency": efficiency, "tasks": tasks, "routing": routing,
}
"""Reports with the signature ``f(conn, start, end, machine=None, tool=None, **options)``."""
