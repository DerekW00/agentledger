"""Collect records from every configured machine and put them in the store.

Each machine runs the same collector file: the local machine as a child process, a remote machine through
``ssh <target> python3 -`` with the collector source on stdin. Nothing is installed or written on a remote.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Callable, Iterator, List, Optional, Sequence, Tuple

from .config import Config

try:
    import fcntl
except ImportError:  # not a POSIX system: syncs are not serialized
    fcntl = None  # type: ignore[assignment]

COLLECTOR = Path(__file__).with_name("collector.py")
OVERLAP_SECONDS = 300.0
MAX_SECONDS = 3600.0
CHECK_SECONDS = 30.0
# The connection carries the collector and its records, nothing else: no agent, X11 or port forwarding, no
# terminal, no local command, whatever the user's ssh configuration says.
SSH_OPTIONS = (
    "-C", "-a", "-x", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
    "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
)
SSH_FAILED = 255
MAX_NOTES = 20
# What one collector run may send. A read of every file of a heavy user is some hundred megabytes.
MAX_SPOOL_BYTES = 4 << 30
MAX_LINE_CHARS = 16 << 20
MAX_CLOCK = 1e11  # seconds since 1970; a larger value is not a clock
_ERROR_TAIL_BYTES = 1 << 16
_UNFINISHED = "unfinished_sync"


@dataclass
class SyncResult:
    """Outcome of one machine's sync."""

    machine: str
    ok: bool
    status: str          # 'ok', or a short reason such as 'unreachable' or 'incomplete transfer'
    records: int = 0
    seconds: float = 0.0
    notes: List[str] = field(default_factory=list)  # what a complete run could not read


@dataclass
class _Machine:
    name: str
    kind: str                # 'local' or 'ssh'
    target: Optional[str]


@dataclass
class _Run:
    machine: _Machine
    spool: Path
    code: Optional[int]      # None: the process did not start
    error: str
    seconds: float
    since: float = 0.0       # the file-time limit that the collector got; 0: it read every file
    stopped: str = ""        # why the hub ended the run itself; nothing of such a run is stored


def sync(conn: sqlite3.Connection, cfg: Config, only: Optional[Sequence[str]] = None,
         days: Optional[float] = None, full: bool = False,
         progress: Optional[Callable[[str], None]] = None,
         home: Optional[str] = None) -> List[SyncResult]:
    """Sync the local machine and every machine in ``cfg.machines``.

    ``only`` limits the run to the named machines. ``days`` limits a first read (or a ``full`` read) to
    files changed in the last N days; it never makes a later read skip what is new since the read before it.
    ``full`` ignores the stored position. ``progress`` receives short
    status lines while the run is in progress. ``home`` makes the local collector read transcripts under
    that folder instead of the user's home.

    Raises ValueError, before anything is read, for a machine name that is not configured, a price in the
    configuration that cannot be used, and a store with demo data.
    """
    from . import collector, derive, plan, prices, store

    if store.is_demo(conn):
        raise ValueError("this store holds demo data: it is never synced")
    prices.check(cfg.prices)  # a price that cannot be used must not stop the run after the records are stored
    machines = _machines(cfg, only)
    note = _locked_callback(progress)
    with lock(conn) as free:
        if not free:
            return [SyncResult(m.name, False, "busy: another sync is running") for m in machines]
        _register(conn, cfg)
        if home is None and any(m.kind == "local" for m in machines):
            plan.refresh(conn, cfg)
        mark_unfinished(conn, True)
        now = time.time()
        since = {m.name: _since(conn, m.name, full, days, now, collector.VERSION, cfg.full_read_days)
                 for m in machines}
        results = []
        children: List[subprocess.Popen] = []
        with tempfile.TemporaryDirectory(prefix="agentledger-") as spool_dir:
            def work(numbered: Tuple[int, _Machine]) -> _Run:
                number, machine = numbered
                argv, stdin = _command(machine, since[machine.name], cfg.store_text, home)
                # Not named after the machine: two names can differ only in case, and a disk can ignore case.
                run = _collect(machine, argv, stdin, Path(spool_dir) / ("%d.jsonl" % number), note, children)
                run.since = since[machine.name]
                return run

            with ThreadPoolExecutor(max_workers=max(1, min(8, len(machines)))) as pool:
                try:
                    runs = list(pool.map(work, enumerate(machines)))
                except BaseException:  # Ctrl-C or the end of the program: do not wait an hour for a collector
                    for child in list(children):
                        child.kill()
                    raise
            for run in runs:
                try:
                    results.append(_ingest(conn, store, run, note))
                except Exception as error:  # the records of one machine must not stop the others, or the costs
                    results.append(_failed(conn, run, error))
        if not cfg.store_text:
            store.forget_text(conn)
        prices.load_prices(conn, cfg.prices)
        derive.derive(conn)
        mark_unfinished(conn, False)
    return results


def stale_machines(conn: sqlite3.Connection, cfg: Config, max_age_s: float) -> List[str]:
    """The configured machines whose last sync attempt is older than ``max_age_s``, or that had none.

    A machine whose ssh target changed had none: the attempts were made on another computer.
    """
    now = time.time()
    known = {row["name"]: row for row in conn.execute("SELECT name, kind, target, last_try_at FROM machines")}
    wanted = [(cfg.local_name, "local", None)] + [(name, "ssh", cfg.machines[name]) for name in sorted(cfg.machines)]
    return [name for name, kind, target in wanted
            if name not in known or known[name]["last_try_at"] is None
            or now - known[name]["last_try_at"] > max_age_s
            or (known[name]["kind"], known[name]["target"]) != (kind, target)]


def unfinished(conn: sqlite3.Connection) -> bool:
    """True when a sync stored records and did not get to their costs and turns: it failed or was stopped.

    The next sync puts that right, so a caller that finds this runs one whatever the age of the data.
    """
    return conn.execute("SELECT 1 FROM meta WHERE key = ?", (_UNFINISHED,)).fetchone() is not None


def mark_unfinished(conn: sqlite3.Connection, value: bool) -> None:
    """Set or clear the mark that ``unfinished`` reads. Set it before a change that costs and turns must follow."""
    if value:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (_UNFINISHED, repr(time.time())))
    else:
        conn.execute("DELETE FROM meta WHERE key = ?", (_UNFINISHED,))
    conn.commit()


def check_machine(cfg: Config, name: str) -> Tuple[bool, str]:
    """Return (reachable, detail) for one configured machine, without reading any transcript."""
    if name == cfg.local_name:
        return True, "local, Python " + sys.version.split()[0]
    target = cfg.machines.get(name)
    if target is None:
        return False, "not configured"
    argv = ["ssh", *SSH_OPTIONS, "--", target, "python3", "--version"]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=CHECK_SECONDS)
    except subprocess.TimeoutExpired:
        return False, "no answer in %d seconds" % CHECK_SECONDS
    except OSError as exc:
        return False, "cannot run ssh: %s" % exc
    out = (done.stdout or done.stderr).decode("utf-8", "replace").strip()
    if done.returncode == 0:
        return True, out or "ok"
    if done.returncode == SSH_FAILED:
        return False, "unreachable: " + _last_line(done.stderr.decode("utf-8", "replace"))
    return False, "python3 failed (exit %d): %s" % (done.returncode, _last_line(out))


def _machines(cfg: Config, only: Optional[Sequence[str]]) -> List[_Machine]:
    if cfg.local_name in cfg.machines:
        raise ValueError("machine name %r is used for both the local machine and a remote" % cfg.local_name)
    machines = [_Machine(cfg.local_name, "local", None)]
    machines += [_Machine(name, "ssh", target) for name, target in sorted(cfg.machines.items())]
    if only:
        unknown = sorted(set(only) - {m.name for m in machines})
        if unknown:
            raise ValueError("unknown machine: " + ", ".join(unknown))
        machines = [m for m in machines if m.name in set(only)]
    return machines


def _register(conn: sqlite3.Connection, cfg: Config) -> None:
    """Make the ``machines`` table match the configuration. Stored records are never removed."""
    wanted = {cfg.local_name: ("local", None)}
    wanted.update({name: ("ssh", target) for name, target in cfg.machines.items()})
    for name, (kind, target) in wanted.items():
        # Another kind or target is another computer: what was read from the old one says nothing about its files.
        conn.execute(
            "UPDATE machines SET remote_now = NULL, collector = NULL, last_full_at = NULL, last_try_at = NULL "
            "WHERE name = ? AND (kind IS NOT ? OR target IS NOT ?)", (name, kind, target))
        conn.execute(
            "INSERT INTO machines (name, kind, target) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET kind = excluded.kind, target = excluded.target",
            (name, kind, target),
        )
    marks = ",".join("?" * len(wanted))
    conn.execute("DELETE FROM machines WHERE name NOT IN (%s)" % marks, tuple(wanted))
    conn.commit()


def _since(conn: sqlite3.Connection, name: str, full: bool, days: Optional[float], now: float,
           version: str, full_read_days: int = 0) -> float:
    """Return the file-time limit for one machine's read. 0 reads every file."""
    row = conn.execute("SELECT remote_now, collector, last_full_at FROM machines WHERE name = ?", (name,)).fetchone()
    limit = max(0.0, now - days * 86400.0) if days else 0.0
    if full or row is None or row["remote_now"] is None:
        return limit
    position = max(0.0, row["remote_now"] - OVERLAP_SECONDS)
    if row["collector"] == version and not _full_read_due(row["last_full_at"], now, full_read_days):
        return position
    # Every file is due again (another collector version, or the regular full read). ``days`` can shorten that
    # read, but never so far that it skips what was written since the last read.
    return min(limit, position)


def _full_read_due(last_full_at: Optional[float], now: float, full_read_days: int) -> bool:
    """True when the last read of every file is older than ``full_read_days``.

    The change time of a file does not show every way in which it can arrive (a folder that is moved in, a
    folder that could not be read before, a clock that was set back), so every file is read again now and
    then. A machine that never had such a read keeps the limit that its first read was given.
    """
    return full_read_days > 0 and last_full_at is not None and now - last_full_at >= full_read_days * 86400.0


def _command(machine: _Machine, since: float, store_text: bool,
             home: Optional[str]) -> Tuple[List[str], Optional[Path]]:
    """Return (argv, file to send on stdin) for one machine's collector run."""
    flags = ["--since", repr(float(since))]
    if not store_text:
        flags.append("--no-text")
    if machine.kind == "local":
        if home:
            flags += ["--home", home]
        return [sys.executable, str(COLLECTOR), *flags], None
    return ["ssh", *SSH_OPTIONS, "--", str(machine.target), "python3", "-", *flags], COLLECTOR


class _Tail:
    """Reads a stream to its end in a thread and keeps only the last part: the other side decides how much it sends."""

    def __init__(self, stream: IO[bytes], keep: int) -> None:
        self._stream, self._keep, self._data = stream, keep, bytearray()
        self._thread = threading.Thread(target=self._drain, name="collector-errors", daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        try:
            while True:
                chunk = self._stream.read1(1 << 16)  # type: ignore[attr-defined]
                if not chunk:
                    break
                self._data += chunk
                del self._data[:-self._keep]
        except (OSError, ValueError):  # the stream was closed
            pass

    def text(self) -> str:
        """What was read last. Call it after the process has ended."""
        self._thread.join(2.0)  # a helper process of ssh can keep the stream open: do not wait for that
        if not self._thread.is_alive():
            self._stream.close()
        return bytes(self._data).decode("utf-8", "replace")


def _collect(machine: _Machine, argv: List[str], stdin_file: Optional[Path], spool: Path,
             note: Callable[[str], None], children: Optional[List[subprocess.Popen]] = None) -> _Run:
    """Run one collector and write its output to ``spool``. ``children`` holds the process while it runs."""
    started = time.time()
    stopped = ""
    stdin = open(stdin_file, "rb") if stdin_file else None
    try:
        with open(os.open(spool, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
            try:
                proc = subprocess.Popen(argv, stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
            except OSError as exc:
                return _Run(machine, spool, None, str(exc), time.time() - started)
            if children is not None:
                children.append(proc)
            killer = threading.Timer(MAX_SECONDS, proc.kill)
            killer.daemon = True
            killer.start()
            assert proc.stdout is not None and proc.stderr is not None
            errors = _Tail(proc.stderr, _ERROR_TAIL_BYTES)
            size, lines, last_note = 0, 0, started
            try:
                while True:
                    chunk = proc.stdout.read1(1 << 16)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_SPOOL_BYTES:
                        stopped = "stopped: the collector sent more than %d MB" % (MAX_SPOOL_BYTES >> 20)
                        proc.kill()
                        break
                    out.write(chunk)
                    lines += chunk.count(b"\n")
                    if time.time() - last_note >= 2.0:
                        last_note = time.time()
                        note("%s: reading, %s records" % (machine.name, format(lines, ",")))
            finally:
                killer.cancel()
                proc.stdout.close()
            code = proc.wait()
            if children is not None:
                children.remove(proc)
            tail = errors.text()
            error = _last_line(tail) if code else ""
    finally:
        if stdin:
            stdin.close()
    return _Run(machine, spool, code, error, time.time() - started, stopped=stopped)


def _records(spool: Path) -> Iterator[dict]:
    """Yield the records of a spool file.

    Text before the ``hello`` record is skipped: a remote shell profile can print to stdout. After it, a
    line that is not JSON raises ``ValueError``, so that a damaged transfer is never stored in part. The
    ``bye`` record ends the run: what a remote shell prints after it is not read.
    """
    started = False
    with open(spool, "r", encoding="utf-8", errors="replace") as handle:
        while True:
            line = handle.readline(MAX_LINE_CHARS)
            if not line:
                break
            if len(line) >= MAX_LINE_CHARS and not line.endswith("\n"):
                raise ValueError("a line has more than %d characters" % MAX_LINE_CHARS)
            line = line.strip()
            if not line:
                continue
            if not started:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not (isinstance(record, dict) and record.get("k") == "hello"):
                    continue
                started = True
                yield record
                continue
            record = json.loads(line)
            if isinstance(record, dict):
                yield record
                if record.get("k") == "bye":
                    return


def _ingest(conn: sqlite3.Connection, store, run: _Run, note: Callable[[str], None]) -> SyncResult:
    """Store one collector run and record the outcome in ``machines``."""
    name, started = run.machine.name, time.time()
    result = None
    if run.code is None:
        status = "cannot start: " + run.error
    elif run.stopped:
        status = run.stopped
    else:
        note("%s: storing" % name)
        result = store.ingest(conn, name, _records(run.spool))
        if result.complete:
            status = "ok"
        elif run.code == SSH_FAILED and run.machine.kind == "ssh":
            status = "unreachable" + (": " + run.error if run.error else "")
        elif run.code:
            status = "collector failed (exit %d)" % run.code + (": " + run.error if run.error else "")
        else:
            status = "incomplete transfer" + (": " + result.warnings[-1] if result.warnings else "")
    now = time.time()
    notes: List[str] = []
    if result is not None and result.complete:
        hello = result.hello or {}
        before = conn.execute("SELECT remote_now, last_full_at FROM machines WHERE name = ?", (name,)).fetchone()
        clock = _clock(hello.get("now"))
        full_at = started if run.since <= 0 else before["last_full_at"]
        notes = _notes(conn, name, result, full_at)
        if run.since > 0 and clock is not None and before["remote_now"] is not None and clock < before["remote_now"]:
            # Files written since the last sync can have a change time before the limit of this read.
            notes.append("the clock of this machine went back: the next sync reads every file again")
            clock = None
        conn.execute(
            "UPDATE machines SET last_try_at = ?, last_ok_at = ?, last_status = 'ok', remote_now = ?, "
            "collector = ?, py = ?, last_full_at = ?, notes = ? WHERE name = ?",
            (now, now, clock, _label(hello.get("collector")), _label(hello.get("py")), full_at, json.dumps(notes),
             name),
        )
    else:
        conn.execute("UPDATE machines SET last_try_at = ?, last_status = ? WHERE name = ?", (now, status[:300], name))
    conn.commit()
    # Definitions and plan readings come with every run, so they do not count as something new that was read.
    records = (sum(count for kind, count in result.counts.items() if kind not in ("definition", "limit"))
               if result is not None and result.complete else 0)
    return SyncResult(name, status == "ok", status[:300], records, run.seconds + (time.time() - started), notes)


def _notes(conn: sqlite3.Connection, name: str, result, full_at: Optional[float]) -> List[str]:
    """What a complete run of ``name`` could not read, as short lines.

    A file that was not read counts until a read of every file no longer finds it.
    """
    unread = conn.execute(
        "SELECT skipped, COUNT(*) FROM files WHERE machine = ? AND skipped IS NOT NULL AND seen_at >= ? "
        "GROUP BY skipped ORDER BY skipped", (name, full_at or 0.0)).fetchall()
    notes = ["%d %s not read: %s" % (count, "file" if count == 1 else "files", reason) for reason, count in unread]
    warnings = (result.bye or {}).get("warnings")
    notes += [_clean(text[:300]) for text in (warnings if isinstance(warnings, list) else []) if isinstance(text, str)]
    notes += result.warnings
    if len(notes) > MAX_NOTES:
        notes = notes[:MAX_NOTES] + ["and %d more" % (len(notes) - MAX_NOTES)]
    return notes


def _clock(value: object) -> Optional[float]:
    """A clock value from a remote machine, or None when it is not a usable number.

    The next read starts from this value, so a wrong type must not reach the store: with None the next
    read is a full one.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # a whole number of hundreds of digits
        return None
    return number if math.isfinite(number) and 0 <= number <= MAX_CLOCK else None


def _label(value: object) -> Optional[str]:
    return _clean(value[:40]) if isinstance(value, str) else None


def _clean(text: str) -> str:
    """Text from another machine as valid Unicode. JSON can carry half of a character pair (a lone surrogate),
    which can be neither stored nor printed."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _failed(conn: sqlite3.Connection, run: _Run, error: Exception) -> SyncResult:
    """Record that the records of one machine could not be stored. The other machines go on."""
    conn.rollback()
    status = _clean("failed: %s: %s" % (type(error).__name__, " ".join(str(error).split())))[:300]
    conn.execute("UPDATE machines SET last_try_at = ?, last_status = ? WHERE name = ?",
                 (time.time(), status, run.machine.name))
    conn.commit()
    return SyncResult(run.machine.name, False, status, 0, run.seconds)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else ""


def _locked_callback(progress: Optional[Callable[[str], None]]) -> Callable[[str], None]:
    """Wrap ``progress`` so that worker threads can call it one at a time."""
    lock = threading.Lock()

    def note(text: str) -> None:
        if progress is not None:
            with lock:
                progress(text)

    return note


def _db_file(conn: sqlite3.Connection) -> Optional[str]:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or None
    return None


@contextmanager
def lock(conn: sqlite3.Connection) -> Iterator[bool]:
    """Hold the advisory lock of a sync, a file next to the store. Yield False when another process holds it."""
    db_file = _db_file(conn)
    if fcntl is None or not db_file:
        yield True
        return
    with open(os.open(db_file + ".lock", os.O_WRONLY | os.O_CREAT, 0o600), "w") as handle:
        os.chmod(db_file + ".lock", 0o600)  # a lock file of an older version can be readable by others
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
