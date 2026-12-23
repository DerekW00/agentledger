"""Insert rows into a test store. Each function fills sensible defaults, so a test states only what matters."""
from __future__ import annotations

import itertools
import sqlite3
from typing import Any

from agentledger import store

NOW = 1_800_000_000.0        # 2027-01-15 08:00:00 UTC
MIDNIGHT = 1_799_971_200.0   # 2027-01-15 00:00:00 UTC
DAY = 86_400.0

_ids = itertools.count(1)


def new_store() -> sqlite3.Connection:
    return store.connect(":memory:")


def _insert(conn: sqlite3.Connection, table: str, defaults: dict, values: dict) -> str:
    row = dict(defaults, **values)
    conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (table, ", ".join(row), ", ".join("?" * len(row))),
                 list(row.values()))
    conn.commit()
    return row.get("id", "")


def _record(prefix: str) -> dict:
    return {"tool": "claude", "id": "%s_%04d" % (prefix, next(_ids)), "machine": "laptop"}


def call(conn: sqlite3.Connection, **values: Any) -> str:
    """A priced call in thread ``main-1``, one hour before NOW."""
    return _insert(conn, "calls", dict(_record("msg"), thread="main-1", ts=NOW - 3600, model="claude-opus-5-6",
                                       effort="high", in_tok=100, out_tok=10, cost=1.0), values)


def prompt(conn: sqlite3.Connection, **values: Any) -> str:
    """A human prompt in thread ``main-1``, one hour before NOW, that is its own root."""
    defaults = dict(_record("prompt"), thread="main-1", ts=NOW - 3600, origin="human", text="add a test")
    defaults["root_prompt"] = values.get("id", defaults["id"])
    return _insert(conn, "prompts", defaults, values)


def thread(conn: sqlite3.Connection, id: str, **values: Any) -> str:
    """A main thread that is its own root."""
    return _insert(conn, "threads", dict(_record("thread"), id=id, kind="main", root_thread=id), values)


def agent(conn: sqlite3.Connection, id: str, **values: Any) -> str:
    """An agent thread under ``main-1``."""
    return _insert(conn, "threads", dict(_record("thread"), id=id, kind="agent", parent="main-1",
                                         root_thread="main-1", agent_type="searcher"), values)


def spawn(conn: sqlite3.Connection, **values: Any) -> str:
    return _insert(conn, "spawns", dict(_record("toolu"), thread="main-1", ts=NOW - 3600, kind="agent"), values)


def run(conn: sqlite3.Connection, id: str, **values: Any) -> str:
    return _insert(conn, "runs", dict(_record("run"), id=id, thread="main-1", start_ts=NOW - 3600), values)


def event(conn: sqlite3.Connection, type: str, **values: Any) -> str:
    return _insert(conn, "events", dict(_record("event"), type=type, thread="main-1", ts=NOW - 3600), values)


def definition(conn: sqlite3.Connection, id: str, mtime: float = NOW - 30 * DAY, **values: Any) -> None:
    """A definition on ``laptop`` that is in force from ``mtime``. ``id`` is ``agent:<type>`` or ``default:main``.

    A row ends where the next row of the same definition starts. The last row is open when it is current,
    and ends at its ``last_seen`` when it is not.
    """
    scope, name = id.split(":", 1)
    row = dict(dict(machine="laptop", tool="claude", id=id, mtime=mtime, since=mtime, scope=scope, name=name,
                    path="/home/alex/.claude/%s" % name, first_seen=mtime, last_seen=NOW, current=1), **values)
    _insert(conn, "definitions", row, {})
    key = (row["machine"], row["tool"], row["id"])
    spans = conn.execute("SELECT first_seen, since, last_seen, current FROM definitions WHERE machine = ? AND tool = ? "
                         "AND id = ? ORDER BY since", key).fetchall()
    for index, span in enumerate(spans):
        later = spans[index + 1][1] if index + 1 < len(spans) else None
        until = later if later is not None else (None if span[3] else span[2])
        conn.execute("UPDATE definitions SET until = ? WHERE machine = ? AND tool = ? AND id = ? AND first_seen = ?",
                     (until,) + key + (span[0],))
    conn.commit()


def machine(conn: sqlite3.Connection, name: str = "laptop", **values: Any) -> None:
    _insert(conn, "machines", dict(name=name, kind="local", last_ok_at=NOW - 60, last_try_at=NOW - 60,
                                   last_status="ok"), values)


def file(conn: sqlite3.Connection, path: str, **values: Any) -> None:
    _insert(conn, "files", dict(machine="laptop", path=path, tool="claude", lines=10, bad_lines=0), values)


def price(conn: sqlite3.Connection, pattern: str, **values: Any) -> None:
    """A price with easy numbers: 4 in, 20 out, 0.2 read, 5 write, 8 write 1h."""
    _insert(conn, "prices", dict(pattern=pattern, input=4, output=20, cache_read=0.2, cache_write=5,
                                 cache_write_1h=8, source="test", as_of="2026-12-22"), values)
