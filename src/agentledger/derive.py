"""Fill the derived columns after a sync (DESIGN 5.3).

Every UPDATE writes only rows whose value differs, so a second run changes nothing. The temp tables are
made with CREATE TABLE AS, which does not count as a row change either.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

from . import prices, store

_Key = Tuple[str, str]  # (tool, id)
_MIN = float("-inf")

# The latest human prompt of a thread at or before a time.
_LATEST_HUMAN = ("(SELECT h.id FROM temp.derive_human h WHERE h.tool = {row}.tool AND h.thread = {thread} "
                 "AND h.ts <= {row}.ts ORDER BY h.ts DESC, h.id DESC LIMIT 1)")

# Same formula as prices.cost(); ``p`` is a row of derive_price.
_COST = """
    (SELECT ((c.in_tok * p.input + c.cr_tok * p.cache_read + c.cw_tok * p.cache_write
              + c.cw1h_tok * ifnull(p.cache_write_1h, p.cache_write))
             * CASE WHEN c.in_tok + c.cr_tok + c.cw_tok + c.cw1h_tok > p.long_over
                    THEN ifnull(p.long_in_mult, 1.0) ELSE 1.0 END
             + c.out_tok * p.output
             * CASE WHEN c.in_tok + c.cr_tok + c.cw_tok + c.cw1h_tok > p.long_over
                    THEN ifnull(p.long_out_mult, 1.0) ELSE 1.0 END)
            / 1e6 * CASE WHEN c.speed = 'fast' THEN ifnull(p.fast_mult, 1.0) ELSE 1.0 END
     FROM temp.derive_price p WHERE p.model = c.model)"""

_TEMP_TABLES = ("derive_span", "derive_human", "derive_start", "derive_price")


class _Agent(NamedTuple):
    """What is known of an agent thread by itself."""

    called: Optional[str]   # the root prompt of the stored prompt of its first call
    spawned: Optional[str]  # the root prompt of the stored prompt of its spawn
    maker: Optional[str]    # the thread that made the spawn
    latest: Optional[str]   # for a first call without a stored prompt: the latest human prompt before it


def derive(conn: sqlite3.Connection) -> None:
    """Recompute every derived column. Idempotent, in one transaction."""
    with store.transaction(conn):
        _root_threads(conn)
        _thread_spans(conn)
        _codex_children(conn)
        _human_prompts(conn)
        _prompt_roots(conn)
        _agent_prompts(conn)
        _prompt_owner(conn, "calls")
        _prompt_owner(conn, "events")
        _costs(conn)
        for table in _TEMP_TABLES:
            conn.execute("DROP TABLE temp." + table)


def _root_threads(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT tool, id, kind, parent, root_thread FROM threads").fetchall()
    threads = {(tool, thread): (kind, parent) for tool, thread, kind, parent, _ in rows}
    roots: Dict[_Key, str] = {}
    for key in threads:
        _follow_parents(key, threads, roots)
    conn.executemany("UPDATE threads SET root_thread = ? WHERE tool = ? AND id = ?",
                     [(roots[(tool, thread)], tool, thread) for tool, thread, _, _, stored in rows
                      if roots[(tool, thread)] != stored])


def _follow_parents(key: _Key, threads: Dict[_Key, Tuple[Optional[str], Optional[str]]],
                    roots: Dict[_Key, str]) -> None:
    """Set the root of ``key`` and of every thread on the way up."""
    path: List[_Key] = []
    on_path = set()
    while key not in roots:
        if key in on_path:  # a cycle has no top: its smallest id stands for all of it
            roots[key] = min(thread for _, thread in path[path.index(key):])
            break
        path.append(key)
        on_path.add(key)
        kind, parent = threads[key]
        if parent is not None and (key[0], parent) in threads:
            key = (key[0], parent)
        else:
            # The main thread of an agent can arrive in a later sync.
            roots[key] = key[1] if parent is None or kind == "main" else parent
    for passed in path:
        roots[passed] = roots[key]


def _thread_spans(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TEMP TABLE derive_span AS
        SELECT tool, thread, min(ts) AS first_ts, max(ts) AS last_ts
        FROM (SELECT tool, thread, ts FROM calls UNION ALL SELECT tool, thread, ts FROM prompts)
        WHERE ts IS NOT NULL AND thread IS NOT NULL
        GROUP BY tool, thread""")
    conn.execute("""
        UPDATE threads SET first_ts = s.first_ts, last_ts = s.last_ts
        FROM temp.derive_span s
        WHERE threads.tool = s.tool AND threads.id = s.thread
          AND (threads.first_ts IS NOT s.first_ts OR threads.last_ts IS NOT s.last_ts)""")


def _codex_children(conn: sqlite3.Connection) -> None:
    """Set ``threads.spawn`` of every Codex thread to the spawn that started it.

    The collector gives no such value for Codex. ``spawns.child`` keeps only what a transcript says, so that a guess
    can never pass for that: every run makes all guesses again, and a child that arrives late gets its own spawn.
    """
    spawns = conn.execute("SELECT id, thread, ts, label, child FROM spawns "
                          "WHERE tool = 'codex' AND kind = 'codex_agent' ORDER BY id").fetchall()
    threads = conn.execute("SELECT id, parent, label, first_ts, spawn FROM threads WHERE tool = 'codex' "
                           "ORDER BY id").fetchall()
    started = _named_children(spawns, {row["id"]: row["first_ts"] for row in threads})
    linked = set(started.values())
    waiting: Dict[_Key, List[sqlite3.Row]] = defaultdict(list)  # (parent thread, label) -> spawns
    for spawn in spawns:
        if spawn["id"] not in linked and spawn["thread"] and spawn["label"]:
            waiting[spawn["thread"], spawn["label"]].append(spawn)
    children: Dict[_Key, List[sqlite3.Row]] = defaultdict(list)
    for thread in threads:
        parts = (thread["label"] or "").split("/")
        for start in range(1, len(parts)):
            key = (thread["parent"], "/".join(parts[start:]))
            if key in waiting and thread["id"] not in started:
                children[key].append(thread)
    for key in sorted(children, key=lambda key: (-len(key[1]), key)):  # the longest label says the most
        free = [thread for thread in children[key] if thread["id"] not in started]
        started.update((thread["id"], spawn["id"]) for spawn, thread in _pairs(waiting[key], free))
    conn.executemany("UPDATE threads SET spawn = ? WHERE tool = 'codex' AND id = ?",
                     [(started.get(row["id"]), row["id"]) for row in threads if started.get(row["id"]) != row["spawn"]])


def _named_children(spawns: List[sqlite3.Row], first_ts: Dict[str, Optional[float]]) -> Dict[str, str]:
    """Child thread -> spawn, for the children that a spawn names.

    A transcript names a child once. A store of an older version can also hold guesses in ``spawns.child``, always
    for a spawn before the right one, so of several spawns the last one before the child started counts.
    """
    best: Dict[str, Tuple[Tuple[bool, float], str]] = {}
    for spawn in spawns:
        if spawn["child"]:
            ts = _MIN if spawn["ts"] is None else spawn["ts"]
            start = first_ts.get(spawn["child"])
            rank = ((start is None or ts <= start, ts), spawn["id"])
            best[spawn["child"]] = max(best.get(spawn["child"], rank), rank)
    return {child: spawn for child, (_, spawn) in best.items()}


def _pairs(spawns: List[sqlite3.Row], threads: List[sqlite3.Row]) -> List[Tuple[sqlite3.Row, sqlite3.Row]]:
    """Give each spawn at most one of the threads, none of which started before its spawn.

    The last spawn chooses first and takes the closest thread, so a thread whose own spawn is known is not given to
    an earlier one. An unknown time fits everything and is used last.
    """
    later = sorted(threads, key=lambda row: (row["first_ts"] is None, row["first_ts"], row["id"]))
    open_: List[sqlite3.Row] = []  # threads that started after the spawn at hand, the closest at the end
    pairs = []
    for spawn in sorted(spawns, key=lambda row: (row["ts"] is not None, row["ts"], row["id"]), reverse=True):
        while later and (spawn["ts"] is None or later[-1]["first_ts"] is None or later[-1]["first_ts"] >= spawn["ts"]):
            open_.append(later.pop())
        if open_:
            pairs.append((spawn, open_.pop()))
    # Spawns that overlap start their children in the same order.
    timed = [pair for pair in pairs if pair[0]["ts"] is not None and pair[1]["first_ts"] is not None]
    others = [pair for pair in pairs if pair[0]["ts"] is None or pair[1]["first_ts"] is None]
    return others + list(zip(sorted((spawn for spawn, _ in timed), key=lambda row: (row["ts"], row["id"])),
                             sorted((thread for _, thread in timed), key=lambda row: (row["first_ts"], row["id"]))))


def _human_prompts(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TEMP TABLE derive_human AS SELECT tool, thread, ts, id FROM prompts "
                 "WHERE origin = 'human' AND thread IS NOT NULL AND ts IS NOT NULL")
    conn.execute("CREATE INDEX temp.derive_human_ts ON derive_human (tool, thread, ts, id)")


def _prompt_roots(conn: sqlite3.Connection) -> None:
    thread = ("CASE WHEN p.tool = 'codex' AND t.kind IS NOT 'main' "
              "THEN ifnull(t.root_thread, p.thread) ELSE p.thread END")
    rows = conn.execute(
        "SELECT p.tool, p.id, p.root, p.root_prompt, p.origin = 'human', "
        "CASE WHEN p.origin = 'human' THEN p.id ELSE {} END "
        "FROM prompts p LEFT JOIN threads t ON t.tool = p.tool AND t.id = p.thread".format(
            _LATEST_HUMAN.format(row="p", thread=thread))).fetchall()
    nearest = {(tool, prompt): human for tool, prompt, _, _, _, human in rows}
    links = {(tool, prompt): (tool, root) for tool, prompt, root, _, is_human, _ in rows
             if root is not None and not is_human and (tool, root) in nearest}
    roots: Dict[_Key, Optional[str]] = {}
    for key in nearest:
        _follow_roots(key, links, nearest, roots)
    conn.executemany("UPDATE prompts SET root_prompt = ? WHERE tool = ? AND id = ?",
                     [(roots[(tool, prompt)], tool, prompt) for tool, prompt, _, stored, _, _ in rows
                      if roots[(tool, prompt)] != stored])


def _follow_roots(key: _Key, links: Dict[_Key, _Key], nearest: Dict[_Key, Optional[str]],
                  roots: Dict[_Key, Optional[str]]) -> None:
    """Set the root prompt of ``key`` and of every prompt that its ``root`` chain passes."""
    path: List[_Key] = []
    on_path = set()
    while key not in roots:
        if key in on_path:  # a cycle leads nowhere: each prompt in it uses its own thread
            for member in path[path.index(key):]:
                roots[member] = nearest[member]
            break
        path.append(key)
        on_path.add(key)
        if key in links:
            key = links[key]
        else:
            roots[key] = nearest[key]
    for passed in path:
        roots.setdefault(passed, roots[key])


def _agent_prompts(conn: sqlite3.Connection) -> None:
    """Set ``threads.root_prompt`` of every agent thread, and keep in derive_start the prompt that started it.

    The prompt of its spawn started an agent. A spawn that an agent made can be without a stored prompt: then it
    is the root prompt of the thread that made it. The root prompt of a thread is that of its first call.
    """
    agents = _agents(conn)
    starts: Dict[_Key, Optional[str]] = {}
    for key in agents:
        _follow_makers(key, agents, starts)
    # A function brings the values into SQL: rows that are inserted, also in a temp table, count as changes.
    conn.create_function("derive_started_by", 2, lambda tool, thread: starts.get((tool, thread)))
    conn.execute("CREATE TEMP TABLE derive_start AS SELECT tool, id AS thread, derive_started_by(tool, id) AS prompt "
                 "FROM threads WHERE kind IS NOT 'main'")
    conn.create_function("derive_started_by", 2, None)
    conn.execute("CREATE INDEX temp.derive_start_thread ON derive_start (tool, thread, prompt)")
    roots = {key: _agent_root(key, agents, starts) for key in agents}  # a main thread has none
    stored = conn.execute("SELECT tool, id, root_prompt FROM threads").fetchall()
    conn.executemany("UPDATE threads SET root_prompt = ? WHERE tool = ? AND id = ?",
                     [(roots.get((tool, thread)), tool, thread) for tool, thread, prompt in stored
                      if roots.get((tool, thread)) != prompt])


def _agents(conn: sqlite3.Connection) -> Dict[_Key, _Agent]:
    spawns: Dict[Tuple[str, str, str], List[sqlite3.Row]] = defaultdict(list)  # (tool, column, value) -> spawns
    for spawn in conn.execute("""
            SELECT s.tool, s.id, s.child, CASE WHEN s.kind = 'workflow' THEN s.run END AS run, s.thread, s.ts,
                   p.root_prompt
            FROM spawns s LEFT JOIN prompts p ON p.tool = s.tool AND p.id = s.prompt
            ORDER BY s.ts IS NULL, s.ts, s.id"""):
        for column in ("id", "child", "run"):
            if spawn[column] is not None:
                spawns[spawn["tool"], column, spawn[column]].append(spawn)
    agents = {}
    for row in conn.execute("""
            SELECT t.tool, t.id, t.spawn, t.run, c.ts AS first_ts, p.root_prompt AS called,
                   CASE WHEN c.id IS NOT NULL AND p.id IS NULL THEN {} END AS latest
            FROM threads t
            LEFT JOIN calls c ON c.tool = t.tool AND c.id = (
                SELECT f.id FROM calls f INDEXED BY calls_thread_ts
                WHERE f.tool = t.tool AND f.thread = t.id AND f.ts IS NOT NULL ORDER BY f.ts, f.id LIMIT 1)
            LEFT JOIN prompts p ON p.tool = c.tool AND p.id = c.prompt
            WHERE t.kind IS NOT 'main'""".format(_LATEST_HUMAN.format(row="c", thread="ifnull(t.root_thread, t.id)"))):
        # The spawn that the thread names, else one that names the thread, else the one that started its workflow run.
        started_by = [spawn for column, value in (("id", row["spawn"]), ("child", row["id"]))
                      for spawn in spawns.get((row["tool"], column, value), ())]
        started_by += _run_start(spawns.get((row["tool"], "run", row["run"]), ()), row["first_ts"])
        agents[row["tool"], row["id"]] = _Agent(
            row["called"], _first(spawn["root_prompt"] for spawn in started_by),
            _first(spawn["thread"] for spawn in started_by), row["latest"])
    return agents


def _run_start(spawns: Sequence[sqlite3.Row], first_ts: Optional[float]) -> List[sqlite3.Row]:
    """Of the spawns of one workflow run, in the order of their times, the one that started a thread.

    A run that was resumed has several: the thread was started by the last one before its first call. No other
    one stands in for it when its prompt is not stored.
    """
    if first_ts is None:
        return list(spawns[:1])
    earlier = [spawn for spawn in spawns if spawn["ts"] is not None and spawn["ts"] <= first_ts]
    return earlier[-1:] or list(spawns[:1])


def _first(values: Iterable[Optional[str]]) -> Optional[str]:
    return next((value for value in values if value is not None), None)


def _follow_makers(key: _Key, agents: Dict[_Key, _Agent], starts: Dict[_Key, Optional[str]]) -> None:
    """Set the prompt that started ``key`` and every agent on the way up that has to be known for it."""
    path: List[_Key] = []
    on_path = set()
    while key in agents and key not in starts and key not in on_path:
        path.append(key)
        on_path.add(key)
        if agents[key].spawned is not None:
            break
        key = (key[0], agents[key].maker or "")
    for tool, thread in reversed(path):
        agent = agents[tool, thread]
        starts[tool, thread] = _first((agent.spawned, _agent_root((tool, agent.maker or ""), agents, starts)))


def _agent_root(key: _Key, agents: Dict[_Key, _Agent], starts: Dict[_Key, Optional[str]]) -> Optional[str]:
    """The root prompt of an agent thread. None for any other thread."""
    return _first((agents[key].called, starts.get(key), agents[key].latest)) if key in agents else None


def _prompt_owner(conn: sqlite3.Connection, table: str) -> None:
    """Set ``root_prompt`` of calls or events.

    It is that of their prompt. Without a stored prompt, a row of an agent thread belongs to the prompt that
    started the agent, also when the agent works on after the user's next prompt. Any other row belongs to the
    latest human prompt before it.
    """
    root_thread = "ifnull((SELECT t.root_thread FROM threads t WHERE t.tool = r.tool AND t.id = r.thread), r.thread)"
    owner = ("CASE WHEN EXISTS (SELECT 1 FROM prompts p WHERE p.tool = r.tool AND p.id = r.prompt) "
             "THEN (SELECT p.root_prompt FROM prompts p WHERE p.tool = r.tool AND p.id = r.prompt) "
             "ELSE coalesce((SELECT a.prompt FROM temp.derive_start a WHERE a.tool = r.tool AND a.thread = r.thread), "
             "{}) END").format(_LATEST_HUMAN.format(row="r", thread=root_thread))
    conn.execute("UPDATE {0} AS r SET root_prompt = {1} WHERE root_prompt IS NOT {1}".format(table, owner))


def _costs(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TEMP TABLE derive_price AS SELECT m.model, p.* "
                 "FROM (SELECT DISTINCT model FROM calls WHERE model IS NOT NULL) m "
                 "JOIN main.prices p ON p.pattern = " + prices.MATCH_SQL.format(model="m.model"))
    conn.execute("CREATE INDEX temp.derive_price_model ON derive_price (model)")
    conn.execute("UPDATE calls AS c SET cost = {0} WHERE cost IS NOT {0}".format(_COST))
