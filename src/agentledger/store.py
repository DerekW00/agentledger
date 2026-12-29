"""The SQLite store: connection, schema, and ingest of collector records."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, Union

from . import config

SCHEMA_VERSION = 2
RECORD_SCHEMA = 1
MIN_SQLITE = (3, 33, 0)  # UPDATE ... FROM
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")
_BATCH = 5000
_MIRROR_NAME_CHARS = 12
# Limits for the numbers of a record. No real count, size or time comes near them. Without them one record from
# a machine could make a sum overflow, or give a time that no clock function takes, and every report would fail.
_MAX_COUNT = 10 ** 10
_MAX_REAL = 1e15
_LABEL_CHARS = 100
_MAX_WINDOW_MIN = 366 * 1440
LIMIT_TOOLS = ("claude", "codex", "antigravity")
_MAX_TIME = 1e11  # seconds since 1970: the year 5138


def connect(db_file: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    """Open the store, creating the file and the schema when needed.

    ``db_file`` defaults to the configured location. ``":memory:"`` gives a private in-memory store.
    Rows come back as ``sqlite3.Row``.
    """
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise sqlite3.DatabaseError("agentledger needs SQLite %d.%d or newer (this Python has %s)" % (
            MIN_SQLITE[0], MIN_SQLITE[1], sqlite3.sqlite_version))
    target = str(db_file) if db_file is not None else str(config.paths().db_file)
    on_disk = target != ":memory:"
    if on_disk:
        Path(target).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # SQLite gives the files that it puts next to the store (-wal, -shm) the mode of the store file.
        os.close(os.open(target, os.O_RDWR | os.O_CREAT, 0o600))
        for name in (target, target + "-wal", target + "-shm"):
            if os.path.exists(name):
                os.chmod(name, 0o600)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    if on_disk:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    found = _schema_version(conn)
    if found is None:
        conn.executescript(_SCHEMA_FILE.read_text(encoding="utf-8"))
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
        conn.commit()
    elif found != str(SCHEMA_VERSION):
        try:
            _upgrade(conn, target)
        except BaseException:
            conn.close()
            raise
    return conn


# Version of a store -> the statements that make the next version of it. A step stays as it is once it is released,
# also when schema.sql changes later. Each step keeps every row: transcripts that a tool has deleted since then
# are only in the store.
_UPGRADES: Dict[int, Tuple[str, ...]] = {
    1: ("""CREATE TABLE IF NOT EXISTS limits (
          tool TEXT NOT NULL, id TEXT NOT NULL, name TEXT, scope TEXT, plan TEXT, window_min INTEGER, used REAL,
          resets_at REAL, ts REAL, machine TEXT NOT NULL, mirror TEXT, src_ts REAL, PRIMARY KEY (tool, id)
        ) WITHOUT ROWID""",),
}


def _upgrade(conn: sqlite3.Connection, target: str) -> None:
    """Bring an older store to ``SCHEMA_VERSION`` in one transaction: all steps, or none."""
    with transaction(conn):
        found = _schema_version(conn) or ""  # read again: another process can have done it while this one waited
        version = int(found) if found.isdigit() else 0
        if version > SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                "the store %s is from a newer version of agentledger (schema %s, this version has %d). Install the "
                "newer version again. The file was not changed" % (target, found, SCHEMA_VERSION))
        if version != SCHEMA_VERSION and version not in _UPGRADES:
            raise sqlite3.DatabaseError("the store %s has the unknown schema %r. The file was not changed" % (
                target, found))
        for step in range(version, SCHEMA_VERSION):
            for statement in _UPGRADES[step]:
                conn.execute(statement)
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema'", (str(SCHEMA_VERSION),))


def _schema_version(conn: sqlite3.Connection) -> Optional[str]:
    """The schema that the store was made with, or None for a new file.

    A store that is complete is opened without a write, so a reader never waits for a sync that is storing.
    """
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return None
    return None if row is None else str(row[0])


def is_demo(conn: sqlite3.Connection) -> bool:
    """True for a store that holds invented data (``tests/demo_store.py``). Such a store is never synced."""
    return conn.execute("SELECT 1 FROM meta WHERE key = 'demo'").fetchone() is not None


def forget_text(conn: sqlite3.Connection) -> int:
    """Erase every stored prompt preview, also from the unused parts of the file. Return how many there were.

    A sync does this when ``store_text`` is off: the collector then sends no preview, and a record without one
    does not remove the preview that an earlier sync stored.
    """
    with transaction(conn):
        removed = conn.execute("UPDATE prompts SET text = NULL WHERE text IS NOT NULL").rowcount
        if removed:
            conn.execute("DELETE FROM meta WHERE key = 'text_erased'")
    if conn.execute("SELECT 1 FROM meta WHERE key = 'text_erased'").fetchone() is None:
        _erase_unused(conn)
    return removed


def _erase_unused(conn: sqlite3.Connection) -> None:
    """Write the file again without what was removed from it: SQLite leaves removed text in the file.

    Another program that reads the store can stop this. The next sync then tries again.
    """
    try:
        conn.execute("VACUUM")
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except sqlite3.OperationalError:
        return
    if not busy:
        with transaction(conn):
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('text_erased', '1')")


@contextmanager
def transaction(conn: sqlite3.Connection, mode: str = "IMMEDIATE") -> Iterator[None]:
    """Run the block in one explicit transaction, whatever isolation level the connection has.

    Commits on success, rolls back on any exception. The caller must have no open transaction.
    """
    isolation_level = conn.isolation_level
    conn.isolation_level = None  # stops sqlite3 from opening and committing transactions on its own
    try:
        conn.execute("BEGIN " + mode)
        try:
            yield
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.isolation_level = isolation_level


@dataclass
class IngestResult:
    """Outcome of one ingest. ``complete`` is False when nothing was written."""

    complete: bool
    hello: Optional[dict] = None
    bye: Optional[dict] = None
    counts: Dict[str, int] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str):
        raise TypeError("not a text value")
    # JSON can carry lone surrogates, which SQLite cannot store.
    return value if value.isascii() else value.encode("utf-8", "replace").decode("utf-8")


def _int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if not isinstance(value, (int, float, str)):
        raise TypeError("not a number")
    number = int(value)
    if not 0 <= number <= _MAX_COUNT:
        raise OverflowError("not a count")
    return number


def _count(value: Any) -> int:
    return _int(value) or 0


def _real(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError("not a number")
    number = float(value)
    if not abs(number) <= _MAX_REAL:  # also refuses NaN
        raise ValueError("not a number that can be used")
    return number


def _time(value: Any) -> Optional[float]:
    number = _real(value)
    if number is not None and not 0 <= number <= _MAX_TIME:
        raise ValueError("not a time")
    return number


def _flags(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, (list, tuple)) or not all(isinstance(flag, str) for flag in value):
        raise TypeError("not a list of text values")
    return ",".join(sorted({_text(flag) or "" for flag in value} - {""}))


def _label(value: Any) -> Optional[str]:
    """A short name that is shown to the user: printable characters only."""
    label = "".join(char for char in _text(value) or "" if char.isprintable())[:_LABEL_CHARS].strip()
    return label or None


def _limit_name(value: Any) -> str:
    label = _label(value)
    if label is None:
        raise ValueError("missing name")
    return label


def _window_min(value: Any) -> int:
    minutes = _int(value)
    if minutes is None or not 0 < minutes <= _MAX_WINDOW_MIN:
        raise ValueError("not a window")
    return minutes


_Column = Tuple[str, str, Callable[[Any], Any]]  # contract key, column, converter


def _columns(convert: Callable[[Any], Any], *names: str) -> Tuple[_Column, ...]:
    return tuple((name, name, convert) for name in names)


_TOKENS: Tuple[_Column, ...] = tuple(
    (key, key + "_tok", _count) for key in ("in", "cr", "cw", "cw1h", "out", "think"))

# kind -> (table, columns besides tool, id, machine, mirror and src_ts)
_KINDS: Dict[str, Tuple[str, Tuple[_Column, ...]]] = {
    "call": ("calls", _columns(_text, "thread", "prompt", "model", "req_model", "effort", "speed", "stop", "skill")
             + _columns(_time, "ts") + _columns(_int, "tools") + _TOKENS),
    "prompt": ("prompts", _columns(_text, "thread", "origin", "root", "text", "command")
               + _columns(_time, "ts") + _columns(_int, "chars") + _columns(_flags, "flags")),
    "thread": ("threads", _columns(_text, "kind", "parent", "spawn", "run", "agent_type", "label", "phase", "cwd",
                                   "branch", "entry", "version", "title")
               + _columns(_time, "first_ts", "last_ts") + _columns(_real, "reported_cost") + _columns(_count, "stub")),
    "spawn": ("spawns", _columns(_text, "thread", "call", "prompt", "kind", "agent_type", "req_model", "req_effort",
                                 "label", "run", "child", "status")
              + _columns(_time, "ts") + _columns(_int, "background")),
    "run": ("runs", _columns(_text, "thread", "name", "status")
            + _columns(_int, "agents") + _columns(_real, "duration_ms") + _columns(_time, "start_ts")),
    "event": ("events", _columns(_text, "thread", "prompt", "type", "s")
              + _columns(_time, "ts") + _columns(_real, "n")),
    "limit": ("limits", _columns(_limit_name, "name") + _columns(_label, "scope", "plan")
              + _columns(_window_min, "window_min")
              + _columns(_real, "used") + _columns(_time, "resets_at", "ts")),
}
RECORD_TABLES = tuple(table for table, _ in _KINDS.values())

_FILE_COLUMNS: Tuple[_Column, ...] = (
    _columns(_int, "size", "lines", "bad_lines") + _columns(_time, "mtime") + _columns(_text, "skipped"))

_DEFINITION_COLUMNS: Tuple[_Column, ...] = _columns(_text, "scope", "name", "model", "effort", "path")

# These describe the winning copy as a whole, so the other copy never fills them.
_WINNER_ONLY = {"machine", "mirror", "src_ts", "stub"} | {column for _, column, _ in _TOKENS}


def _column_names(kind: str) -> List[str]:
    return ["tool", "id"] + [column for _, column, _ in _KINDS[kind][1]] + ["machine", "mirror", "src_ts"]


def _stage_name(table: str) -> str:
    return "ingest_" + table


def _stage_ddl(kind: str) -> str:
    return "CREATE TEMP TABLE {} ({})".format(_stage_name(_KINDS[kind][0]), ", ".join(_column_names(kind)))


def _stage_insert(kind: str) -> str:
    names = _column_names(kind)
    return "INSERT INTO temp.{} ({}) VALUES ({})".format(
        _stage_name(_KINDS[kind][0]), ", ".join(names), ", ".join("?" * len(names)))


def _token_total(row: str) -> str:
    return "({0}.in_tok + {0}.cr_tok + {0}.cw_tok + {0}.cw1h_tok + {0}.out_tok)".format(row)


def _reporter(row: str) -> str:
    """SQL value: the machine whose run reported a copy. For a mirror copy ``machine`` is the origin, not that."""
    return "ifnull(substr({0}.mirror, 1, instr({0}.mirror, ':') - 1), {0}.machine)".format(row)


def _incoming_wins(kind: str) -> str:
    """SQL condition: the incoming copy (``excluded``) beats the stored copy (``t``). DESIGN 5.2, in order."""
    rules = []
    if kind == "call":
        rules.append(("({} > 0)".format(_token_total("excluded")), "({} > 0)".format(_token_total("t"))))
    if kind == "thread":
        rules.append(("(excluded.stub = 0)", "(t.stub = 0)"))
    rules.append(("(excluded.mirror IS NULL)", "(t.mirror IS NULL)"))
    if kind == "call":
        rules.append((_token_total("excluded"), _token_total("t")))
    rules.append(("-ifnull(excluded.src_ts, 9e999)", "-ifnull(t.src_ts, 9e999)"))
    whens = " ".join("WHEN {0} <> {1} THEN {0} > {1}".format(new, old) for new, old in rules)
    # Copies of one machine that tie on everything: the one read last wins.
    return "CASE {} ELSE {} <= {} END".format(whens, _reporter("excluded"), _reporter("t"))


def _merged(column: str, wins: str) -> str:
    """SQL value of one column after the incoming and the stored copy are merged."""
    new, old = "excluded." + column, "t." + column
    if column in _WINNER_ONLY:
        return "CASE WHEN {} THEN {} ELSE {} END".format(wins, new, old)
    if column == "flags":  # NOT NULL in the schema: '' is its empty value
        return "CASE WHEN {0} THEN ifnull(nullif({1}, ''), {2}) ELSE ifnull(nullif({2}, ''), {1}) END".format(
            wins, new, old)
    return "CASE WHEN {0} THEN ifnull({1}, {2}) ELSE ifnull({2}, {1}) END".format(wins, new, old)


def _merge_sql(kind: str) -> str:
    table, names = _KINDS[kind][0], _column_names(kind)
    wins = _incoming_wins(kind)
    source = ["ifnull((SELECT a.machine FROM mirror_alias a WHERE a.mirror = s.mirror), s.machine)"
              if name == "machine" else "s." + name for name in names]
    updates = ["{} = {}".format(name, _merged(name, wins)) for name in names[2:]]
    return ("INSERT INTO main.{table} AS t ({names}) SELECT {source} FROM temp.{stage} s WHERE true ORDER BY s.rowid "
            "ON CONFLICT (tool, id) DO UPDATE SET {updates}").format(
                table=table, names=", ".join(names), source=", ".join(source), stage=_stage_name(table),
                updates=", ".join(updates))


class _Stage:
    """Converts records and collects them in temp tables, so that the store is locked only for the merge."""

    def __init__(self, conn: sqlite3.Connection, machine: str) -> None:
        self.conn = conn
        self.machine = machine
        self.counts: Dict[str, int] = {}
        self.skipped: Dict[str, int] = {}
        self.files: List[tuple] = []
        self.definitions: List[tuple] = []
        self._rows: Dict[str, List[tuple]] = {kind: [] for kind in _KINDS}
        self._inserts = {kind: _stage_insert(kind) for kind in _KINDS}
        for kind in _KINDS:
            conn.execute(_stage_ddl(kind))

    def add(self, record: Any) -> None:
        """Stage one record. Unknown kinds are ignored; records that cannot be used are counted."""
        kind = record.get("k") if isinstance(record, dict) else None
        if not isinstance(kind, str):
            self.skipped["unnamed"] = self.skipped.get("unnamed", 0) + 1
            return
        if kind not in ("file", "definition") and kind not in _KINDS:
            return
        try:
            if kind == "file":
                row = self._file_row(record)
            elif kind == "definition":
                row = self._definition_row(record)
            else:
                row = self._row(kind, record)
        except (TypeError, ValueError, OverflowError):
            self.skipped[kind] = self.skipped.get(kind, 0) + 1
            return
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if kind == "file":
            self.files.append(row)
            return
        if kind == "definition":
            self.definitions.append(row)
            return
        rows = self._rows[kind]
        rows.append(row)
        if len(rows) >= _BATCH:
            self._flush(kind)

    def flush(self) -> None:
        for kind in _KINDS:
            self._flush(kind)

    def _flush(self, kind: str) -> None:
        self.conn.executemany(self._inserts[kind], self._rows[kind])
        self._rows[kind].clear()

    def _row(self, kind: str, record: dict) -> tuple:
        values = [_required(record, "tool"), _required(record, "id")]
        if kind == "limit" and values[0] not in LIMIT_TOOLS:
            raise ValueError("a limit of an unknown tool")
        values.extend([convert(record.get(key)) for key, _, convert in _KINDS[kind][1]])
        folder = _text(record.get("mirror"))
        if folder:
            values += ["mirror:" + folder[:_MIRROR_NAME_CHARS], self.machine + ":" + folder]
        else:
            values += [self.machine, None]
        values.append(_time(record.get("src_ts")))
        return tuple(values)

    def _file_row(self, record: dict) -> tuple:
        key = (self.machine, _required(record, "path"), _required(record, "tool"))
        return key + tuple(convert(record.get(name)) for name, _, convert in _FILE_COLUMNS)

    def _definition_row(self, record: dict) -> tuple:
        mtime = _time(record.get("mtime"))
        if mtime is None:
            raise ValueError("missing mtime")
        key = (self.machine, _required(record, "tool"), _required(record, "id"), mtime)
        return key + tuple(convert(record.get(name)) for name, _, convert in _DEFINITION_COLUMNS)


def _required(record: dict, key: str) -> str:
    value = _text(record.get(key))
    if not value:
        raise ValueError("missing " + key)
    return value


def _guarded(records: Iterable[Any], failures: List[str]) -> Iterator[Any]:
    """Yield the records; an exception from the source ends the stream and is noted in ``failures``."""
    try:
        yield from records
    except Exception as error:
        failures.append("the record stream failed: {}: {}".format(type(error).__name__, error))


def ingest(conn: sqlite3.Connection, machine: str, records: Iterable[Any]) -> IngestResult:
    """Merge the records of one collector run on ``machine`` into the store (DESIGN 5.2).

    All or nothing: a run without a final ``bye``, with another record schema, or whose iterable raises
    leaves the store as it was and gives ``complete=False``.
    """
    result = IngestResult(complete=False)
    failures: List[str] = []
    try:
        with transaction(conn, "DEFERRED"):
            stage = _Stage(conn, machine)
            for record in _guarded(records, failures):
                kind = record.get("k") if isinstance(record, dict) else None
                result.bye = record if kind == "bye" else None
                if kind == "hello" and result.hello is None:
                    result.hello = record
                stage.add(record)
            stage.flush()
        for kind, count in stage.skipped.items():
            result.warnings.append("{}: skipped {} malformed record(s)".format(kind, count))
        if failures:
            result.warnings.extend(failures)
        elif result.hello is None or result.hello.get("schema") != RECORD_SCHEMA:
            result.warnings.append("no hello record with schema {}".format(RECORD_SCHEMA))
        elif result.bye is None:
            result.warnings.append("incomplete run: no bye record at the end")
        else:
            with transaction(conn):
                _merge(conn, machine, stage)
            result.complete = True
            result.counts = stage.counts
        return result
    finally:
        for table in RECORD_TABLES:
            conn.execute("DROP TABLE IF EXISTS temp." + _stage_name(table))


def _merge(conn: sqlite3.Connection, machine: str, stage: _Stage) -> None:
    renamed = _update_aliases(conn, machine)
    for kind in _KINDS:
        conn.execute(_merge_sql(kind))
    for mirror, owner in renamed:
        for table in RECORD_TABLES:
            conn.execute("UPDATE {} SET machine = ? WHERE mirror = ? AND machine <> ?".format(table),
                         (owner, mirror, owner))
    now = time.time()
    _merge_definitions(conn, machine, stage.definitions, now, _definitions_read(conn, machine, now))
    names = ["machine", "path", "tool"] + [column for _, column, _ in _FILE_COLUMNS] + ["seen_at"]
    conn.executemany(
        "INSERT INTO files ({}) VALUES ({}) ON CONFLICT (machine, path) DO UPDATE SET {}".format(
            ", ".join(names), ", ".join("?" * len(names)),
            ", ".join("{0} = excluded.{0}".format(name) for name in names[2:])),
        (row + (now,) for row in stage.files))


def _definitions_read(conn: sqlite3.Connection, machine: str, now: float) -> Optional[float]:
    """Note that a run of ``machine`` reported its definitions at ``now``. Return the time of the run before it."""
    key = "definitions_read:" + machine
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, repr(now)))
    try:
        return None if row is None else float(row[0])
    except (TypeError, ValueError):
        return None


def _merge_definitions(conn: sqlite3.Connection, machine: str, rows: List[tuple], now: float,
                       previous: Optional[float] = None) -> None:
    """Store the definitions of one complete run as history (DESIGN 5.1).

    One row is one span of time in which a definition had one model and one effort. A run that reports the
    same two values keeps the row; other values, or a definition that comes back, start a new row. ``previous``
    is the time of the run before this one, which did not report what is new now.
    """
    names = [column for _, column, _ in _DEFINITION_COLUMNS]
    reported: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows:
        new = dict(zip(["machine", "tool", "id", "mtime"] + names, row))
        known = reported.get((new["tool"], new["id"]))
        if known is None or new["mtime"] >= known["mtime"]:  # two files can give one name: the newer file counts
            reported[new["tool"], new["id"]] = new
    key = "machine = ? AND tool = ? AND id = ?"
    for old in conn.execute("SELECT * FROM definitions WHERE machine = ? AND current = 1", (machine,)).fetchall():
        where = (machine, old["tool"], old["id"])
        new = reported.pop((old["tool"], old["id"]), None)
        if new is not None and (new["model"], new["effort"]) == (old["model"], old["effort"]):
            conn.execute(
                "UPDATE definitions SET last_seen = ?, mtime = ?, scope = ?, name = ?, path = ? WHERE {} "
                "AND first_seen = ?".format(key),
                (now, new["mtime"], new["scope"], new["name"], new["path"]) + where + (old["first_seen"],))
            continue
        # Gone: the span ends when it was last seen. Changed: it ends where the new span starts.
        until = old["last_seen"]
        if new is not None:
            until = new["since"] = _definition_start(new["mtime"], old["last_seen"], now)
            reported[old["tool"], old["id"]] = new
        conn.execute("UPDATE definitions SET current = 0, until = ? WHERE {} AND first_seen = ?".format(key),
                     (until, ) + where + (old["first_seen"],))
    for new in reported.values():
        where = (machine, new["tool"], new["id"])
        start = new["since"] if "since" in new else _definition_start(new["mtime"], previous, now)
        conn.execute(
            "INSERT OR REPLACE INTO definitions (machine, tool, id, first_seen, last_seen, since, until, mtime, "
            "{}, current) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, {}, 1)".format(", ".join(names),
                                                                           ", ".join("?" * len(names))),
            where + (now, now, start, new["mtime"]) + tuple(new[name] for name in names))


def _definition_start(mtime: float, seen_otherwise: Optional[float], now: float) -> float:
    """When a new definition row came into force.

    The file's change time, but not before ``seen_otherwise``: the last time at which the hub saw another value,
    or no such definition (a file can be put back with its old change time). Never in the future.
    """
    return min(now, mtime if seen_otherwise is None else max(mtime, seen_otherwise))


def _update_aliases(conn: sqlite3.Connection, machine: str) -> List[Tuple[str, str]]:
    """Learn which machine each mirror folder belongs to. Return the (mirror, machine) pairs that changed.

    A session can also have been copied by hand to a machine that is not the folder's origin, so the machine
    that shares the most records with the folder is taken. The counts are kept in ``meta``, because the merge
    replaces the mirror copies that they come from.
    """
    changed = []
    for mirror, seen in _meetings(conn, machine).items():
        key = "mirror_votes:" + mirror
        stored = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        votes: Dict[str, int] = json.loads(stored[0]) if stored else {}
        for owner, records in seen.items():
            votes[owner] = max(votes.get(owner, 0), records)
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                     "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, json.dumps(votes, sort_keys=True)))
        owner = min(votes, key=lambda name: (-votes[name], name))
        alias = conn.execute("SELECT machine FROM mirror_alias WHERE mirror = ?", (mirror,)).fetchone()
        if alias is None or alias[0] != owner:
            conn.execute("INSERT INTO mirror_alias (mirror, machine) VALUES (?, ?) "
                         "ON CONFLICT (mirror) DO UPDATE SET machine = excluded.machine", (mirror, owner))
            changed.append((mirror, owner))
    return changed


def _meetings(conn: sqlite3.Connection, machine: str) -> Dict[str, Dict[str, int]]:
    """Count the records with one copy staged and one stored, exactly one of them a mirror: mirror -> owner -> count.

    A pair whose original is on the machine that reports the mirror says nothing about the folder's origin.
    """
    found: Dict[str, Dict[str, int]] = {}
    own_mirrors = machine + ":"
    for table in RECORD_TABLES:
        join = "FROM temp.{} s CROSS JOIN main.{} t ON t.tool = s.tool AND t.id = s.id ".format(
            _stage_name(table), table)
        pairs = conn.execute(
            "SELECT mirror, owner, count(*) FROM ("
            "SELECT s.mirror AS mirror, t.machine AS owner, s.tool, s.id " + join +
            "WHERE s.mirror IS NOT NULL AND t.mirror IS NULL AND t.machine <> ? "
            "UNION SELECT t.mirror, s.machine, s.tool, s.id " + join +
            "WHERE s.mirror IS NULL AND t.mirror IS NOT NULL AND substr(t.mirror, 1, ?) <> ?"
            ") GROUP BY mirror, owner",
            (machine, len(own_mirrors), own_mirrors))
        for mirror, owner, records in pairs:
            owners = found.setdefault(mirror, {})
            owners[owner] = owners.get(owner, 0) + records
    return found
