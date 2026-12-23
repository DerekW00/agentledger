import _path  # noqa: F401
import base64
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest import mock

import demo_store
from agentledger import reports, server, store
from agentledger.config import Config
from agentledger.sync import SyncResult

PAGE = Path(server.__file__).with_name("page.html")
EMBEDDED = re.compile(r'<script id="data" type="application/json">(.*?)</script>', re.S)
SYNC_HEADERS = {"X-Agentledger": "1", "Content-Type": "application/json"}


SCRIPT_SOURCES = re.compile(r"script-src ([^;]*)")


def script_hash(page):
    """The policy source for the one script of a page, computed like a browser does."""
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert len(scripts) == 1, len(scripts)
    return "'sha256-%s'" % base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode("ascii")


def meta_policy(page):
    return re.search(r'<meta http-equiv="Content-Security-Policy"\s+content="([^"]*)"', page).group(1)


def embedded(page):
    """The data in a page, read like a browser does: up to the first closing script tag."""
    return json.loads(EMBEDDED.search(page).group(1))


class FakeSync:
    """Stands in for ``sync.sync``. It never touches a transcript or another machine."""

    def __init__(self):
        self.calls = []
        self.error = None
        self.started = threading.Event()
        self.go_on = threading.Event()
        self.go_on.set()

    def __call__(self, conn, cfg, only=None):
        self.calls.append(only)
        self.started.set()
        if not self.go_on.wait(10):
            raise AssertionError("the test did not let the sync go on")
        if self.error:
            raise self.error
        return [SyncResult(demo_store.LOCAL, True, "ok", 3, 0.5, ["1 file not read: no zstd"])]


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.home, True)
        cls.db_file = demo_store.create(cls.home / "demo", sessions_per_day=1.0)

    def setUp(self):
        self.sync = FakeSync()
        self.addCleanup(self.sync.go_on.set)
        self.cfg = Config(local_name=demo_store.LOCAL)
        self.server = self.start(self.db_file, self.sync)

    def start(self, db_file, sync_fn):
        made = server.make_server(0, db_file, self.cfg, sync_fn, timer=False)
        thread = threading.Thread(target=made.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(made.server_close)
        self.addCleanup(made.shutdown)
        return made

    def ask(self, method, path, headers=None, body=None, to=None):
        """Send a request and return the response, with its body in ``body``."""
        conn = http.client.HTTPConnection("127.0.0.1", (to or self.server).server_port, timeout=10)
        with closing(conn):
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            response.body = response.read().decode("utf-8")
        return response

    def get_json(self, path, status=200):
        response = self.ask("GET", path)
        self.assertEqual(response.status, status, response.body)
        return json.loads(response.body)

    def post_sync(self, max_age_s=None):
        body = None if max_age_s is None else json.dumps({"max_age_s": max_age_s})
        response = self.ask("POST", "/api/sync", SYNC_HEADERS, body)
        self.assertEqual(response.status, 200, response.body)
        return json.loads(response.body)

    def finished(self):
        self.assertTrue(self.server.syncer.wait(10))
        return self.get_json("/api/status")


class RoutesTest(ServerCase):
    def test_the_page_holds_the_data_of_the_last_seven_days(self):
        response = self.ask("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
        data = embedded(response.body)
        self.assertIs(data["live"], True)
        self.assertEqual(data["meta"]["days"], 7)
        self.assertGreater(data["summary"]["totals"]["calls"], 0)

    def test_the_page_takes_its_filters_from_the_address(self):
        page = self.ask("GET", "/?days=30&machine=%s&tool=codex&by=effort" % demo_store.REMOTE)
        meta = embedded(page.body)["meta"]
        self.assertEqual((meta["days"], meta["machine"], meta["tool"]), (30, demo_store.REMOTE, "codex"))

    def test_an_address_that_cannot_be_used_opens_the_page_and_not_an_error(self):
        for query, wanted in (("days=0", (7, None, None)), ("days=x&tool=codex", (7, None, None)),
                              ("days=30&machine=nowhere&tool=codex", (30, None, "codex")),
                              ("days=30&tool=nothing", (30, None, None)), ("days=7&days=8", (7, None, None)),
                              ("machine=", (7, None, None)),
                              ("&".join("a%d=1" % n for n in range(30)), (7, None, None))):
            with self.subTest(query=query):
                response = self.ask("GET", "/?" + query)
                self.assertEqual(response.status, 200)
                meta = embedded(response.body)["meta"]
                self.assertEqual((meta["days"], meta["machine"], meta["tool"]), wanted)

    def test_a_visit_that_another_site_started_does_not_sync_by_itself(self):
        for site, wanted in ((None, True), ("none", True), ("same-origin", True), ("cross-site", False),
                             ("same-site", False), ("CROSS-SITE", False), ("", False), ("anything", False)):
            with self.subTest(site=site):
                page = self.ask("GET", "/", {} if site is None else {"Sec-Fetch-Site": site})
                self.assertIs(embedded(page.body).get("auto_sync", True), wanted)
        self.assertEqual(self.sync.calls, [])

    def test_only_the_script_of_the_page_may_run(self):
        page = self.ask("GET", "/")
        source = script_hash(page.body)
        self.assertEqual(SCRIPT_SOURCES.findall(page.getheader("Content-Security-Policy")), [source])
        self.assertEqual(SCRIPT_SOURCES.findall(meta_policy(page.body)), [source])
        for path in ("/api/status", "/api/dashboard", "/nothing"):
            with self.subTest(path=path):
                policy = self.ask("GET", path).getheader("Content-Security-Policy")
                self.assertEqual(SCRIPT_SOURCES.findall(policy), ["'none'"])

    def test_dashboard_has_the_report_keys(self):
        data = self.get_json("/api/dashboard?days=7")
        with closing(store.connect(self.db_file)) as conn:
            self.assertEqual(set(data), set(reports.dashboard(conn, 7, None, None)))
        self.assertLessEqual({"tasks", "routing"}, set(data))

    def test_filters_reach_the_report(self):
        meta = self.get_json("/api/dashboard?days=30&machine=%s&tool=codex" % demo_store.REMOTE)["meta"]
        self.assertEqual((meta["days"], meta["machine"], meta["tool"]), (30, demo_store.REMOTE, "codex"))

    def test_bad_filters_are_refused(self):
        for query in ("days=0", "days=-1", "days=x", "days=", "days=1.5", "days=99999", "days=%D9%A7",
                      "days=7&days=8", "machine=nowhere", "machine=", "tool=nothing", "tool="):
            with self.subTest(query=query):
                self.assertIn("error", self.get_json("/api/dashboard?" + query, status=400))

    def test_unknown_path_and_wrong_method(self):
        for method, path, status in (("GET", "/nothing", 404), ("GET", "/page.html", 404),
                                     ("GET", "/../config.ini", 404), ("POST", "/", 405),
                                     ("POST", "/api/dashboard", 405), ("GET", "/api/sync", 405),
                                     ("PUT", "/api/sync", 405), ("DELETE", "/", 405), ("HEAD", "/", 405),
                                     ("OPTIONS", "/api/sync", 405)):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.ask(method, path).status, status)
        self.assertEqual(self.sync.calls, [])

    def test_security_headers_are_on_every_answer(self):
        for path in ("/", "/api/status", "/api/dashboard?days=x", "/nothing"):
            with self.subTest(path=path):
                response = self.ask("GET", path)
                policy = response.getheader("Content-Security-Policy")
                self.assertIn("default-src 'none'", policy)
                self.assertIn("frame-ancestors 'none'", policy)
                self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))

    def test_host_must_name_this_server(self):
        port = self.server.server_port
        for host in ("example.com", "example.com:%d" % port, "127.0.0.1", "127.0.0.1:1",
                     "localhost.example.com:%d" % port):
            for path in ("/", "/api/status", "/api/dashboard"):
                with self.subTest(host=host, path=path):
                    self.assertEqual(self.ask("GET", path, {"Host": host}).status, 403)
        self.assertEqual(self.ask("GET", "/api/status", {"Host": "localhost:%d" % port}).status, 200)

    def test_listens_on_this_machine_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_a_busy_store_is_not_an_error_of_the_page(self):
        with mock.patch.object(server.store, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertIn("busy", self.get_json("/api/dashboard", status=503)["error"])
            page = self.ask("GET", "/")
        self.assertEqual(page.status, 200)
        self.assertEqual(embedded(page.body), {"live": True})

    def test_an_unexpected_error_does_not_show_its_text(self):
        stderr = io.StringIO()
        broken = mock.patch.object(server.reports, "dashboard", side_effect=KeyError("private words"))
        with broken, redirect_stderr(stderr):
            response = self.ask("GET", "/api/dashboard")
        self.assertEqual(response.status, 500)
        self.assertNotIn("private words", response.body)
        self.assertEqual(stderr.getvalue().count("\n"), 1)
        self.assertEqual(self.ask("GET", "/api/status").status, 200)


class SyncTest(ServerCase):
    def test_sync_needs_the_header_and_no_foreign_origin(self):
        own = "http://127.0.0.1:%d" % self.server.server_port
        for headers in ({}, {"X-Agentledger": "0"}, dict(SYNC_HEADERS, Origin="https://example.com"),
                        dict(SYNC_HEADERS, Origin="null"), dict(SYNC_HEADERS, Origin=own + "0"),
                        dict(SYNC_HEADERS, Host="example.com")):
            with self.subTest(headers=headers):
                self.assertEqual(self.ask("POST", "/api/sync", headers).status, 403)
        self.assertEqual(self.sync.calls, [])
        self.assertEqual(self.ask("POST", "/api/sync", dict(SYNC_HEADERS, Origin=own)).status, 200)
        self.finished()
        self.assertEqual(self.sync.calls, [None])

    def test_bad_bodies_start_nothing(self):
        for body, status in (("{", 400), ("[]", 400), ('{"max_age_s": "1"}', 400), ('{"max_age_s": -1}', 400),
                             ('{"max_age_s": true}', 400), ('{"max_age_s": NaN}', 400), ("x" * 5000, 413)):
            with self.subTest(body=body[:20]):
                self.assertEqual(self.ask("POST", "/api/sync", SYNC_HEADERS, body).status, status)
        self.assertEqual(self.sync.calls, [])

    def test_sync_covers_all_machines_and_only_one_runs(self):
        self.sync.go_on.clear()
        first = self.post_sync()
        self.assertEqual((first["running"], first["scope"]), (True, "all"))
        self.assertTrue(self.sync.started.wait(5))
        self.assertTrue(self.post_sync()["running"])
        self.assertFalse(self.server.syncer.sync_local())
        self.sync.go_on.set()
        status = self.finished()
        self.assertEqual(self.sync.calls, [None])
        self.assertEqual((status["running"], status["error"]), (False, None))
        self.assertEqual(status["results"], [{"machine": demo_store.LOCAL, "ok": True, "status": "ok", "records": 3,
                                              "seconds": 0.5, "notes": ["1 file not read: no zstd"]}])

    def test_max_age_skips_a_fresh_sync(self):
        self.post_sync(120)
        self.finished()
        self.post_sync(120)
        self.finished()
        self.assertEqual(len(self.sync.calls), 1)
        self.post_sync(0)
        self.finished()
        self.assertEqual(len(self.sync.calls), 2)

    def test_a_local_sync_does_not_count_as_a_sync_of_all_machines(self):
        self.server.syncer.sync_local()
        self.post_sync(120)
        self.finished()
        self.assertEqual(self.sync.calls, [[demo_store.LOCAL], None])

    def test_reading_never_syncs(self):
        for path in ("/", "/api/dashboard", "/api/status"):
            self.ask("GET", path)
        self.assertEqual(self.sync.calls, [])

    def test_a_failing_sync_leaves_the_server_running(self):
        self.sync.error = RuntimeError("first line\nsecond line")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.post_sync()
            status = self.finished()
        self.assertEqual(status["error"], "RuntimeError: first line second line")
        self.assertEqual(stderr.getvalue().count("\n"), 1)
        self.assertEqual(self.ask("GET", "/").status, 200)
        self.sync.error = None
        self.post_sync()
        self.assertIsNone(self.finished()["error"])

    def test_a_sync_notifies_only_when_the_config_says_so(self):
        for wanted in (False, True):
            self.cfg.plan_notifications = wanted
            with mock.patch.object(server.plan, "notify", side_effect=RuntimeError("no")) as notify, \
                    redirect_stderr(io.StringIO()):
                self.post_sync()
                self.assertIsNone(self.finished()["error"])
            self.assertEqual(notify.called, wanted)

    def test_a_demo_store_is_never_synced(self):
        demo = self.start(self.db_file, None)
        with mock.patch.object(server.sync, "sync") as real:
            response = self.ask("POST", "/api/sync", SYNC_HEADERS, to=demo)
            self.assertFalse(demo.syncer.sync_local())
        self.assertIs(json.loads(response.body)["sync_off"], True)
        self.assertIs(json.loads(response.body)["running"], False)
        real.assert_not_called()


class TimerTest(ServerCase):
    def run_timer(self, rounds):
        """Run the timer without a clock: ``wait`` returns at once and stops the timer after ``rounds`` waits."""
        stop = threading.Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) >= rounds:
                stop.set()

        with mock.patch.object(stop, "wait", wait):
            self.server.syncer.timer(stop)
        return waits

    def set_age(self, seconds):
        with closing(sqlite3.connect(str(self.db_file))) as conn:
            conn.execute("UPDATE machines SET last_ok_at = ? WHERE name = ?", (time.time() - seconds, demo_store.LOCAL))
            conn.commit()

    def test_the_timer_syncs_only_the_local_machine(self):
        self.set_age(3600)
        waits = self.run_timer(3)
        self.assertEqual(self.sync.calls, [[demo_store.LOCAL]] * 3)
        self.assertEqual(waits, [self.cfg.auto_sync_minutes * 60] * 3)

    def test_fresh_data_waits_for_the_next_round(self):
        self.set_age(1)
        self.run_timer(2)
        self.assertEqual(self.sync.calls, [[demo_store.LOCAL]])

    def test_a_failing_sync_does_not_end_the_timer(self):
        self.set_age(3600)
        self.sync.error = RuntimeError("no")
        with redirect_stderr(io.StringIO()):
            self.run_timer(2)
        self.assertEqual(len(self.sync.calls), 2)


class RenderPageTest(unittest.TestCase):
    def test_data_cannot_end_the_script_element(self):
        hostile = "</script><script>alert(1)</script><!-- <SCRIPT> & \u2028\u2029 __AGENTLEDGER_DATA__"
        page = server.render_page({"title": hostile})
        self.assertEqual(embedded(page), {"title": hostile})
        self.assertNotIn("alert(1)</script>", page)
        plain = server.render_page({"title": ""})
        for part in ("<script", "</script", "<!--"):
            self.assertEqual(page.lower().count(part), plain.lower().count(part), part)

    def test_a_saved_page_allows_its_own_script_and_no_other(self):
        hostile = "__AGENTLEDGER_SCRIPT__ <script>alert(1)</script>"
        page = server.render_page({"title": hostile})
        self.assertEqual(SCRIPT_SOURCES.findall(meta_policy(page)), [script_hash(page)])
        self.assertEqual(embedded(page), {"title": hostile})
        self.assertEqual(server.render({"a": 1})[1], script_hash(page))
        for wrong in ("<p>no script</p>", "<script>a</script><script>b</script>"):
            with self.subTest(wrong), self.assertRaises(ValueError):
                server.script_source(wrong)

    def test_live_marks_only_the_page_of_the_server(self):
        self.assertNotIn("live", embedded(server.render_page({"a": 1})))
        self.assertIs(embedded(server.render_page({"a": 1}, live=True))["live"], True)

    def test_numbers_that_are_not_json_are_refused(self):
        with self.assertRaises(ValueError):
            server.render_page({"cost": float("nan")})


class PageSourceTest(unittest.TestCase):
    def setUp(self):
        self.source = PAGE.read_text(encoding="utf-8")

    def test_one_placeholder(self):
        self.assertEqual(self.source.count(server.PLACEHOLDER), 1)

    def test_the_policy_of_the_page_names_its_script_and_nothing_runs_from_an_attribute(self):
        self.assertEqual(self.source.count(server.SCRIPT_PLACEHOLDER), 1)
        self.assertEqual(SCRIPT_SOURCES.findall(meta_policy(self.source)), [server.SCRIPT_PLACEHOLDER])
        self.assertLess(self.source.index(server.SCRIPT_PLACEHOLDER), self.source.index("<script"))
        # The policy stops a handler in an attribute without a word, so the page must not have one.
        self.assertIsNone(re.search(r"<[a-z][^>]*\son[a-z]+\s*=", self.source))
        self.assertNotIn("javascript:", self.source)

    def test_no_address_of_another_host(self):
        addresses = re.findall(r".{0,20}https?://.{0,3}", self.source)
        self.assertEqual(len(addresses), 1, addresses)
        self.assertIn('startsWith("https://")', addresses[0])
        self.assertIsNone(re.search(r"""(?:src|href)=["']?//|url\(|@import""", self.source))

    def test_text_never_becomes_html(self):
        for name in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "createContextualFragment",
                     "DOMParser", "eval(", "new Function", "srcdoc"):
            self.assertNotIn(name, self.source)


# A server whose sync hangs in a pool thread, like one that waits for ssh. A normal exit would wait for that thread.
HANGING_SERVER = """
import time
from concurrent.futures import ThreadPoolExecutor
from agentledger import server, sync

def hang(conn, cfg, only=None):
    ThreadPoolExecutor(1).submit(time.sleep, 60).result()

sync.sync = hang
server.EXIT_WAIT_S = 0.1
server.serve(0, open_browser=False)
"""


class ServeCommandTest(unittest.TestCase):
    """``agentledger serve`` as a process of its own, on a demo store, which is never synced."""

    def setUp(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        self.db_file = demo_store.create(home / "demo", sessions_per_day=0.2)
        self.env = dict(os.environ, AGENTLEDGER_HOME=str(home / "demo"), HOME=str(home), PYTHONPATH=_path.SRC)

    def command(self, port):
        return [sys.executable, "-m", "agentledger", "serve", "--no-open", "--port", str(port)]

    def start(self, command):
        """Start a server process. Return it with a connection to it."""
        process = subprocess.Popen(command, env=self.env, stderr=subprocess.PIPE, universal_newlines=True)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        port = int(re.search(r"http://127\.0\.0\.1:(\d+)/", process.stderr.readline()).group(1))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(conn.close)
        return process, conn

    def test_sigterm_ends_it_cleanly(self):
        process, conn = self.start(self.command(0))
        conn.request("GET", "/api/status")
        self.assertEqual(conn.getresponse().status, 200)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(process.stderr.read(), "")

    def test_sigterm_does_not_wait_for_a_sync_that_hangs(self):
        with closing(sqlite3.connect(str(self.db_file))) as store_conn:
            store_conn.execute("DELETE FROM meta WHERE key = 'demo'")
            store_conn.commit()
        process, conn = self.start([sys.executable, "-c", HANGING_SERVER])
        conn.request("POST", "/api/sync", headers=SYNC_HEADERS)
        self.assertIs(json.loads(conn.getresponse().read().decode("utf-8"))["running"], True)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=10), 0)

    def test_a_port_in_use_gives_one_line_and_an_error_status(self):
        with closing(socket.socket()) as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            port = taken.getsockname()[1]
            done = subprocess.run(self.command(port), env=self.env, stderr=subprocess.PIPE, universal_newlines=True,
                                  timeout=30)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stderr.count("\n"), 1, done.stderr)
        self.assertIn(str(port), done.stderr)


if __name__ == "__main__":
    unittest.main()
