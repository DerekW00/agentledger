"""The dashboard page and the local server that keeps it up to date (DESIGN 8.2, 8.3 and 9).

The server shows private data, so it listens on 127.0.0.1 only and answers only requests that name it as their host.
A timer syncs the local machine. A sync that includes a remote machine starts only with ``POST /api/sync``.
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import math
import os
import re
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union
from urllib.parse import parse_qs, urlsplit

from . import config, notifier, plan, reports, store, sync

HOST = "127.0.0.1"
DEFAULT_DAYS = 7
MAX_DAYS = 3650
MAX_BODY = 4096
MAX_DRAIN = 1 << 20
SYNC_HEADER = "X-Agentledger"
EXIT_WAIT_S = 3.0
PLACEHOLDER = "__AGENTLEDGER_DATA__"
SCRIPT_PLACEHOLDER = "__AGENTLEDGER_SCRIPT__"
# ``{script}`` is what may run: the one script of the page, named by its hash, or nothing.
POLICY = ("default-src 'none'; script-src {script}; style-src 'unsafe-inline'; connect-src 'self'; "
          "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Cache-Control", "no-store"),
)
ROUTES = {"/": "GET", "/api/dashboard": "GET", "/api/status": "GET", "/api/sync": "POST"}

_PAGE_FILE = Path(__file__).with_name("page.html")
_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)
_DAYS = re.compile(r"[0-9]{1,4}\Z")
_HTML_ESCAPES = {ord(char): "\\u%04x" % ord(char) for char in "<>&\u2028\u2029"}

DbFile = Optional[Union[str, Path]]


def script_source(page: str) -> str:
    """The policy source that lets the one script of ``page`` run, and no other script."""
    scripts = _SCRIPT.findall(page)
    if len(scripts) != 1:
        raise ValueError("the page must have exactly one script, it has %d" % len(scripts))
    return "'sha256-%s'" % base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode("ascii")


def render(data: Mapping[str, Any], live: bool = False) -> Tuple[str, str]:
    """The dashboard page with ``data`` embedded, and the policy source of its script (for the header)."""
    page = _PAGE_FILE.read_text(encoding="utf-8")
    script = script_source(page)
    content = json.dumps(dict(data, live=True) if live else data, separators=(",", ":"), allow_nan=False)
    # The data comes last: text in it that looks like a placeholder stays as it is.
    return page.replace(SCRIPT_PLACEHOLDER, script, 1).replace(PLACEHOLDER, content.translate(_HTML_ESCAPES), 1), script


def render_page(data: Mapping[str, Any], live: bool = False) -> str:
    """The dashboard page with ``data`` embedded. With ``live`` the page also talks to the server that sent it."""
    return render(data, live)[0]


class _BadRequest(Exception):
    """The request cannot be answered. ``status`` is the HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class Syncer:
    """Runs at most one sync at a time and remembers the outcome of the last one."""

    def __init__(self, db_file: DbFile, cfg: Optional[config.Config], sync_fn: Optional[Callable[..., Any]]) -> None:
        self._db_file = db_file
        self._cfg = cfg
        self._sync_fn = sync_fn
        self.page = ""  # what a click on a notification opens; the server knows it once it has its port
        self._lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self._last_all: Optional[float] = None
        self._demo: Optional[bool] = None
        self._state: Dict[str, Any] = {"running": False, "scope": None, "started_at": None, "finished_at": None,
                                       "results": [], "error": None}

    def status(self) -> Dict[str, Any]:
        """The running sync, or the last one. ``sync_off`` is True for a demo store, which is never synced."""
        with self._lock:
            state = dict(self._state)
        return dict(state, sync_off=self._is_off())

    def request_all(self, max_age_s: float = 0.0) -> bool:
        """Start a sync of all machines in a worker thread. False when one runs or the last one is recent enough."""
        if self._is_off() or not self._begin("all", max_age_s):
            return False
        threading.Thread(target=self._run, args=("all",), name="sync", daemon=True).start()
        return True

    def sync_local(self) -> bool:
        """Sync the local machine only, in the calling thread. This is all that the timer ever does."""
        if self._is_off() or not self._begin("local"):
            return False
        self._run("local")
        return True

    def local_is_stale(self) -> bool:
        """True when the last good sync of the local machine is older than ``auto_sync_minutes``, or never was."""
        cfg = self._config()
        with closing(store.connect(self._db_file)) as conn:
            row = conn.execute("SELECT last_ok_at FROM machines WHERE name = ?", (cfg.local_name,)).fetchone()
        return row is None or row[0] is None or time.time() - row[0] > cfg.auto_sync_minutes * 60

    def timer(self, stop: threading.Event) -> None:
        """Sync the local machine now if its data is old, then every ``auto_sync_minutes``, until ``stop`` is set."""
        due = self._guarded(self.local_is_stale, default=False)
        while not stop.is_set():
            minutes = self._guarded(lambda: self._config().auto_sync_minutes, default=10)
            if due and minutes > 0:
                self._guarded(self.sync_local, default=False)
            due = True
            stop.wait(max(1, minutes) * 60)

    def wait(self, seconds: float) -> bool:
        """Wait for a running sync to end. False when it still runs after ``seconds``."""
        return self._idle.wait(seconds)

    def _config(self) -> config.Config:
        """The configuration as it is now: a machine can be added while the server runs."""
        return self._cfg if self._cfg is not None else config.load()

    def _is_off(self) -> bool:
        if self._sync_fn is not None:
            return False
        if self._demo is None:
            try:
                with closing(store.connect(self._db_file)) as conn:
                    self._demo = store.is_demo(conn)
            except (sqlite3.Error, OSError):  # not known yet; a sync reports what is wrong with the store
                return False
        return self._demo

    def _begin(self, scope: str, max_age_s: float = 0.0) -> bool:
        now = time.time()
        with self._lock:
            if self._state["running"]:
                return False
            if max_age_s > 0 and self._last_all is not None and 0 <= now - self._last_all < max_age_s:
                return False
            self._state = {"running": True, "scope": scope, "started_at": now, "finished_at": None, "results": [],
                           "error": None}
            self._idle.clear()
            return True

    def _run(self, scope: str) -> None:
        results: List[Dict[str, Any]] = []
        error = None
        try:
            cfg = self._config()
            only = [cfg.local_name] if scope == "local" else None
            with closing(store.connect(self._db_file)) as conn:
                found = (self._sync_fn or sync.sync)(conn, cfg, only=only)
                if cfg.plan_notifications:
                    self._guarded(lambda: plan.notify(conn, None, self._show), default=0)
            results = [{"machine": row.machine, "ok": row.ok, "status": row.status, "records": row.records,
                        "seconds": row.seconds, "notes": list(getattr(row, "notes", ()))} for row in found]
        except Exception as caught:  # a sync that fails must never stop the server
            error = _one_line(caught)
            _complain("sync failed: " + error)
        now = time.time()
        with self._lock:
            self._state.update(running=False, finished_at=now, results=results, error=error)
            if scope == "all":
                self._last_all = now
            self._idle.set()

    def _show(self, title: str, words: str) -> bool:
        try:
            return notifier.show(title, words, self.page)
        except (OSError, subprocess.SubprocessError) as caught:  # one that fails must not undo the memory of others
            _complain("notification failed: " + _one_line(caught))
            return False

    @staticmethod
    def _guarded(action: Callable[[], Any], default: Any) -> Any:
        try:
            return action()
        except Exception as caught:
            _complain("sync timer: " + _one_line(caught))
            return default


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, db_file: DbFile, syncer: Syncer) -> None:
        self.db_file = db_file
        self.syncer = syncer
        self.stop_timer = threading.Event()
        super().__init__((HOST, port), _Handler)
        port = self.server_address[1]
        syncer.page = "http://%s:%d/#plan" % (HOST, port)
        self.hosts = frozenset("%s:%d" % (name, port) for name in (HOST, "localhost", "[::1]"))

    def server_bind(self) -> None:
        # HTTPServer.server_bind also asks the name service for the full host name, which can be slow.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def server_close(self) -> None:
        self.stop_timer.set()
        super().server_close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, socket.timeout)):  # the browser went away: nothing to report
            _complain("request failed: " + _one_line(error))


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 30

    def __getattr__(self, name: str) -> Any:
        # The base class looks up ``do_<METHOD>`` and has its own answer, in HTML, for a method that is not there.
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)

    def _handle(self) -> None:
        try:
            body = self._read_body()
            self._check_host()
            url = urlsplit(self.path)
            self._check_route(url.path)
            if url.path == "/":
                page, script = self._page(url.query)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8", script)
            elif url.path == "/api/dashboard":
                self._send_json(200, self._dashboard(*self._filters(url.query)))
            elif url.path == "/api/status":
                self._send_json(200, self.server.syncer.status())
            else:
                self._check_sync_headers()
                self.server.syncer.request_all(_max_age(body))
                self._send_json(200, self.server.syncer.status())
        except _BadRequest as error:
            self._send_json(error.status, {"error": str(error)})
        except (ConnectionError, socket.timeout):
            raise
        except Exception as error:
            if _is_busy(error):
                self._send_json(503, {"error": "the store is busy, try again"})
                return
            _complain("%s %s failed: %s" % (self.command, urlsplit(self.path).path, _one_line(error)))
            self._send_json(500, {"error": "the server could not answer, its error output says why"})

    def _read_body(self) -> bytes:
        """Read the body before anything else: closing a connection with unread data can lose the answer."""
        if self.headers.get("Transfer-Encoding"):
            raise _BadRequest("a body needs a Content-Length", 411)
        given = self.headers.get("Content-Length", "0").strip()
        if not re.match(r"[0-9]{1,15}\Z", given):
            raise _BadRequest("bad Content-Length")
        length = int(given)
        if length > MAX_BODY:
            left = min(length, MAX_DRAIN)
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    break
                left -= len(chunk)
            raise _BadRequest("the body is too large", 413)
        return self.rfile.read(length)

    def _check_host(self) -> None:
        given = self.headers.get_all("Host") or []
        if len(given) != 1 or given[0].strip().lower() not in self.server.hosts:
            raise _BadRequest("wrong Host header", 403)

    def _check_route(self, path: str) -> None:
        if self.command not in ("GET", "POST"):
            raise _BadRequest("method not allowed", 405)
        if path not in ROUTES:
            raise _BadRequest("not found", 404)
        if self.command != ROUTES[path]:
            raise _BadRequest("method not allowed", 405)

    def _check_sync_headers(self) -> None:
        """Refuse a request that a page from another site can cause (DESIGN 9)."""
        if self.headers.get(SYNC_HEADER) != "1":
            raise _BadRequest("missing header " + SYNC_HEADER, 403)
        own = "http://" + self.headers["Host"].strip().lower()
        if any(origin.strip().lower() != own for origin in self.headers.get_all("Origin") or []):
            raise _BadRequest("wrong Origin header", 403)

    def _filters(self, query: str) -> Tuple[int, Optional[str], Optional[str]]:
        try:
            given = parse_qs(query, keep_blank_values=True, max_num_fields=20)
        except ValueError:
            raise _BadRequest("too many query values")
        if any(len(given.get(name, ())) > 1 for name in ("days", "machine", "tool")):
            raise _BadRequest("a query value is given twice")
        days = given.get("days", [str(DEFAULT_DAYS)])[0]
        if not _DAYS.match(days) or not 1 <= int(days) <= MAX_DAYS:
            raise _BadRequest("days must be a whole number from 1 to %d" % MAX_DAYS)
        return int(days), given.get("machine", [None])[0], given.get("tool", [None])[0]

    def _dashboard(self, days: int, machine: Optional[str], tool: Optional[str],
                   strict: bool = True) -> Dict[str, Any]:
        """The data of the page. A machine or tool that the store does not know is an error, or without ``strict``
        the same as none given."""
        with closing(store.connect(self.server.db_file)) as conn:
            conn.execute("BEGIN")  # one snapshot: a sync that ends in the middle must not mix two states
            if machine is not None and conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM machines WHERE name = :name) "
                    "OR EXISTS (SELECT 1 FROM calls WHERE machine = :name)", {"name": machine}).fetchone()[0] == 0:
                if strict:
                    raise _BadRequest("unknown machine")
                machine = None
            if tool is not None and conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM calls WHERE tool = ?)", (tool,)).fetchone()[0] == 0:
                if strict:
                    raise _BadRequest("unknown tool")
                tool = None
            return reports.dashboard(conn, days, machine, tool)

    def _page(self, query: str) -> Tuple[str, str]:
        """The page with the data that its address asks for, and the policy source of its script.

        A value in the address that cannot be used gives the default: a bookmark must open the page, not an error.
        """
        try:
            days, machine, tool = self._filters(query)
        except _BadRequest:
            days, machine, tool = DEFAULT_DAYS, None, None
        try:
            data = self._dashboard(days, machine, tool, strict=False)
        except sqlite3.OperationalError as error:
            if not _is_busy(error):
                raise
            data = {}  # the page asks for its data itself when it has none
        if not self._came_by_itself():
            data = dict(data, auto_sync=False)
        return render(data, live=True)

    def _came_by_itself(self) -> bool:
        """False when another site sent the browser here: such a visit must not start a sync, which can open ssh.

        A browser says how a request started. A request without that header is not from a page in a browser.
        """
        return self.headers.get("Sec-Fetch-Site", "none").strip().lower() in ("none", "same-origin")

    def _send_json(self, status: int, content: Mapping[str, Any]) -> None:
        self._send(status, json.dumps(content, separators=(",", ":"), allow_nan=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _send(self, status: int, content: bytes, content_type: str, script: str = "'none'") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Security-Policy", POLICY.format(script=script))
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        """Answer a request that the base class could not parse, as JSON like every other error."""
        self.close_connection = True
        self._send_json(int(code), {"error": "bad request"})

    def version_string(self) -> str:
        return "agentledger"

    def log_message(self, format: str, *args: Any) -> None:
        """No access log."""


def make_server(port: int = 8377, db_file: DbFile = None, cfg: Optional[config.Config] = None,
                sync_fn: Optional[Callable[..., Any]] = None, timer: bool = True) -> ThreadingHTTPServer:
    """Bind the dashboard server to 127.0.0.1. Port 0 takes any free port. The caller runs ``serve_forever``.

    ``cfg`` None reads the config file at each sync. ``sync_fn`` replaces ``sync.sync``, and ``timer=False`` turns the
    timer off (tests).
    """
    server = _Server(port, db_file, Syncer(db_file, cfg, sync_fn))
    if timer:
        threading.Thread(target=server.syncer.timer, args=(server.stop_timer,), name="sync-timer", daemon=True).start()
    return server


def serve(port: int = 8377, open_browser: bool = True) -> None:
    """Serve the dashboard until Ctrl-C or SIGTERM."""
    try:
        server = make_server(port)
    except (OSError, OverflowError) as error:
        sys.exit("agentledger: cannot listen on port %d: %s" % (port, _one_line(error)))
    for number in (signal.SIGINT, signal.SIGTERM):
        # shutdown() waits for serve_forever() to return, so it cannot run in the thread that serves.
        signal.signal(number, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    url = "http://%s:%d/" % (HOST, server.server_port)
    print("agentledger: the dashboard is at %s (Ctrl-C stops it)" % url, file=sys.stderr, flush=True)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
    if not server.syncer.wait(EXIT_WAIT_S):
        _exit_now()


def _exit_now() -> None:
    """End the process although a sync still runs.

    A normal exit joins the worker threads of the sync, and those wait for ``ssh`` for up to an hour. The exit
    functions still run: one of them removes the temporary folder with the records that were read so far.
    """
    atexit._run_exitfuncs()
    sys.stderr.flush()
    os._exit(0)


def _max_age(body: bytes) -> float:
    try:
        content = json.loads(body.decode("utf-8")) if body.strip() else {}
    except (ValueError, RecursionError):
        raise _BadRequest("the body is not JSON")
    if not isinstance(content, dict):
        raise _BadRequest("the body must be a JSON object")
    value = content.get("max_age_s", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not (0 <= value < math.inf):
        raise _BadRequest("max_age_s must be a number of 0 or more")
    return value


def _is_busy(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and ("locked" in str(error) or "busy" in str(error))


def _one_line(error: Optional[BaseException]) -> str:
    text = " ".join(str(error).split())[:300]
    return "%s: %s" % (type(error).__name__, text) if text else type(error).__name__


def _complain(message: str) -> None:
    print("agentledger: " + message, file=sys.stderr, flush=True)
