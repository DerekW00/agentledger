import _path  # noqa: F401
import contextlib
import csv
import fcntl
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import _rows as rows
import agentledger
from agentledger import cli, config, service, store
from agentledger.sync import SyncResult

# A program with a thread that waits, as a sync waits for ssh, and a folder as the one that holds its records.
SIGNAL_PROGRAM = """
import os, signal, sys, tempfile, threading, time
sys.path.insert(0, sys.argv[1])
from agentledger import cli
folder = tempfile.TemporaryDirectory()
threading.Thread(target=time.sleep, args=(60,)).start()
if sys.argv[3] == "handled":
    cli.end_on_signals()
print(folder.name, flush=True)
os.kill(os.getpid(), getattr(signal, sys.argv[2]))
time.sleep(60)
"""

REPORT_COMMANDS = ("summary", "models", "turns", "sessions", "tasks", "agents", "routing", "features", "efficiency")
SRC = str(Path(agentledger.__file__).resolve().parent.parent)


class Terminal(io.StringIO):
    def isatty(self):
        return True


class CliCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = {"AGENTLEDGER_HOME": folder.name, "TZ": "UTC", "COLUMNS": "120"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(time.tzset)
        self.addCleanup(patcher.stop)
        time.tzset()
        (self.home / "config.ini").write_text("[agentledger]\nlocal_name = laptop\n", encoding="utf-8")
        self.conn = store.connect()
        self.addCleanup(self.conn.close)
        self.now = time.time()

    def fill(self):
        """A small store with one of everything that the reports show."""
        ts = self.now - 60
        rows.price(self.conn, "claude-")
        rows.thread(self.conn, "main-1", title="Parser work", cwd="/home/alex/proj", entry="cli")
        rows.agent(self.conn, "agent-1", spawn="toolu_1", run="wf_1")
        rows.spawn(self.conn, id="toolu_1", ts=ts, req_model="sonnet", background=1)
        rows.run(self.conn, "wf_1", name="audit", start_ts=ts, agents=1)
        prompt = rows.prompt(self.conn, ts=ts, text="fix the parser " * 12, flags="ultra_effort", command="/plan")
        rows.call(self.conn, ts=ts, root_prompt=prompt, cost=12.345, skill="lint", speed="fast")
        rows.call(self.conn, ts=ts + 5, root_prompt=prompt, cost=1.0, in_tok=30_000)
        rows.call(self.conn, ts=ts + 6, thread="agent-1", root_prompt=prompt, cost=150.0)
        rows.call(self.conn, ts=ts + 7, model="mystery-1", cost=None)
        for kind in ("skill", "compaction", "tool_error"):
            rows.event(self.conn, kind, ts=ts, root_prompt=prompt, s="lint")

    def run_cli(self, *argv, terminal=False):
        out, err = io.StringIO(), io.StringIO()
        if terminal:
            out = Terminal()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main(list(argv))
        return status, out.getvalue(), err.getvalue()

    def ok(self, *argv):
        status, out, err = self.run_cli(*argv)
        self.assertEqual(status, 0, err)
        return out

    def fails(self, *argv):
        status, out, err = self.run_cli(*argv)
        self.assertEqual((status, out), (1, ""))
        self.assertEqual(err.count("\n"), 1, err)
        return err


class FormatTest(unittest.TestCase):
    def check(self, function, cases):
        for value, expected in cases:
            self.assertEqual(function(value), expected, value)

    def test_money(self):
        self.check(cli.money, ((0, "$0.00"), (12.345, "$12.35"), (99.99, "$99.99"), (99.996, "$100"),
                               (1234.4, "$1,234"), (None, "-")))

    def test_tokens(self):
        self.check(cli.tokens, ((950, "950"), (999.7, "1.0k"), (12_300, "12.3k"), (999_960, "1.00M"),
                                (4_560_000, "4.56M"), (1_230_000_000, "1.23B"), (None, "-")))

    def test_duration(self):
        self.check(cli.duration, ((42, "42s"), (59.6, "1m00s"), (190, "3m10s"), (3900, "1h05m"), (None, "-")))

    def test_percent(self):
        self.check(cli.percent, ((0.256, "26%"), (0, "0%"), (None, "-")))

    def test_text_drops_control_characters(self):
        self.check(cli.text, (("a\x1b[31mb\nc", "a [31mb c"), ("", "-")))


class ReportCommandTest(CliCase):
    def test_default_command_is_the_overview(self):
        self.fill()
        out = self.ok("--no-sync")
        self.assertIn("last 30 days", out)
        self.assertEqual(out, self.ok("overview", "--no-sync"))
        self.assertIn("periods", json.loads(self.ok("--no-sync", "--json")))

    def test_every_report_prints_tables_and_json(self):
        self.fill()
        for command in REPORT_COMMANDS:
            out = self.ok(command, "--no-sync")
            note = ["Costs are API list prices of the tokens, not a bill."]
            if command != "agents":  # the call without a price is not part of an agent run
                note = [note[0] + " Not in the sums: 1 call without a known price (mystery-1).",
                        "Set a price, in USD per million tokens:",
                        "agentledger prices set MODEL --input N --output N --cache-read N --cache-write N"]
            self.assertEqual(out.splitlines()[-len(note):], note, command)
            self.assertIn("unpriced", json.loads(self.ok(command, "--no-sync", "--json")))

    def test_plan(self):
        self.assertIn("No plan readings", self.ok("plan", "--no-sync"))
        self.fill()
        self.assertNotIn("Plan limits", self.ok("--no-sync"))
        week = 7 * 86400
        for tool, used, ends, ts in (("codex", 40.0, self.now + week / 2, self.now),
                                     ("claude", 70.0, self.now - 3600, self.now - 7200)):
            self.conn.execute("INSERT INTO limits (tool, id, name, window_min, used, resets_at, ts, machine) "
                              "VALUES (?, 'a', 'weekly', 10080, ?, ?, ?, 'laptop')", (tool, used, ends, ts))
        self.conn.execute("INSERT INTO meta VALUES ('claude_plan', ?)",
                          (json.dumps({"at": 1, "wait": 1, "error": "no answer"}),))
        self.conn.commit()
        out = self.ok("plan", "--no-sync")
        self.assertRegex(out, r"codex +weekly +40% +50% +80%")
        self.assertRegex(out, r"claude +weekly +ended")
        self.assertRegex(out, r"Past windows\n.*\nclaude +weekly .* 70%")
        self.assertIn("No new reading of claude: no answer", out)
        self.assertRegex(out, r"OK +codex +60% unused")
        self.assertRegex(out, r"Not known +claude +the window ended")
        self.assertIn("claude, weekly: reached 100% in 0 of the last 1 window\n", out)
        self.assertRegex(self.ok("--no-sync"), r"(?s)OK +codex.*Plan limits")
        self.assertNotIn("claude", self.ok("plan", "--no-sync", "--tool", "codex").split("No new")[0])
        self.assertEqual(json.loads(self.ok("plan", "--no-sync", "--json"))["limits"][1]["used"], 0.4)

    def test_efficiency_shows_the_first_request_of_main_sessions(self):
        self.fill()
        lines = self.ok("efficiency", "--no-sync").splitlines()
        start = lines.index("First request of main sessions")
        self.assertEqual([line.split() for line in lines[start + 1:start + 3]],
                         [["machine", "tool", "sessions", "median", "p90"], ["laptop", "claude", "1", "100", "100"]])

    def test_tables_fit_the_terminal(self):
        self.fill()
        with mock.patch.dict(os.environ, {"COLUMNS": "80"}):
            for command in REPORT_COMMANDS + ("overview", "session main-1", "doctor"):
                lines = self.ok(*command.split(), "--no-sync").splitlines()
                tables = [line for line in lines if not line.startswith(cli.COST_NOTE)]
                self.assertLessEqual(max(map(len, tables)), 80, command)

    def test_long_text_is_cut_and_numbers_are_right_aligned(self):
        self.fill()
        lines = self.ok("turns", "--no-sync").splitlines()
        self.assertIn("\u2026", lines[2])
        self.assertEqual(lines[1].index("cost") + len("cost"), lines[2].index("$163") + len("$163"))

    def test_a_narrow_terminal_drops_extra_columns_before_it_cuts_model_names(self):
        self.fill()
        self.assertIn("other req", self.ok("models", "--no-sync"))
        with mock.patch.dict(os.environ, {"COLUMNS": "80"}):
            out = self.ok("models", "--no-sync")
        self.assertNotIn("other req", out)
        self.assertIn("claude-opus-5-6", out)

    def test_empty_range(self):
        for command in REPORT_COMMANDS:
            self.assertEqual(self.ok(command, "--no-sync"), "No usage in this range.\n", command)

    def test_filters_and_limit(self):
        self.fill()
        rows.call(self.conn, ts=self.now - 60, thread="main-2", machine="buildbox", tool="codex", cost=2.0)

        def sessions(*argv):
            return [row["id"] for row in json.loads(self.ok("sessions", "--no-sync", "--json", *argv))["rows"]]

        self.assertEqual(sessions(), ["main-1", "main-2"])
        self.assertEqual(sessions("--limit", "1"), ["main-1"])
        self.assertEqual(sessions("--machine", "buildbox"), ["main-2"])
        self.assertEqual(sessions("--tool", "claude"), ["main-1"])

    def test_since_and_until_are_local_days_with_until_included(self):
        for day, cost in ((13, 1.0), (14, 2.0), (15, 4.0), (16, 8.0)):
            rows.call(self.conn, ts=rows.MIDNIGHT + (day - 15) * rows.DAY, cost=cost)

        def cost(*argv):
            return json.loads(self.ok("summary", "--no-sync", "--json", *argv))["totals"]["cost"]

        self.assertEqual(cost("--since", "2027-01-14", "--until", "2027-01-15"), 6.0)

    def test_session(self):
        self.fill()
        out = self.ok("session", "main", "--no-sync")
        self.assertIn("Title: Parser work", out)
        self.assertIn("searcher", out)
        self.assertEqual(json.loads(self.ok("session", "main-1", "--no-sync", "--json"))["session"]["id"], "main-1")

    def test_expected_errors_are_one_line(self):
        self.assertIn("nope", self.fails("session", "nope", "--no-sync"))
        self.assertIn("bad date", self.fails("summary", "--no-sync", "--since", "15.01.2027"))
        self.assertIn("--since", self.fails("summary", "--no-sync", "--until", "2027-01-15"))
        self.assertIn("before", self.fails("summary", "--no-sync", "--since", "2027-01-15", "--until", "2027-01-14"))
        self.assertIn("--days", self.fails("summary", "--no-sync", "--days", "0"))
        self.assertIn("--limit", self.fails("export", "calls", "--no-sync", "--limit", "-1"))
        (self.home / "config.ini").write_text("[machine:buildbox]\nssh = -bad\n", encoding="utf-8")
        self.assertIn("config error", self.fails("summary", "--no-sync"))

    def test_color_only_on_a_terminal_without_no_color(self):
        self.fill()
        with mock.patch.dict(os.environ):
            os.environ.pop("NO_COLOR", None)
            self.assertIn("\x1b[1m", self.run_cli("summary", "--no-sync", terminal=True)[1])
            self.assertNotIn("\x1b", self.run_cli("summary", "--no-sync")[1])
            os.environ["NO_COLOR"] = "1"
            self.assertNotIn("\x1b", self.run_cli("summary", "--no-sync", terminal=True)[1])

    def test_tasks(self):
        self.fill()
        self.conn.execute("UPDATE threads SET branch = 'feature-x'")
        self.conn.commit()
        rows.event(self.conn, "pr_link", s="https://example.com/pr/7", n=7)
        rows.call(self.conn, ts=self.now - 60, thread="main-2", tool="antigravity", cost=2.0)
        with mock.patch.dict(os.environ, {"COLUMNS": "200"}):
            out = self.ok("tasks", "--no-sync")
        self.assertRegex(out, r"proj +feature-x +1 +1 +\$163 .*#7 .*tool err 1, compacted 1")
        self.assertIn("All tasks: 2 sessions, 1 turns, 5 calls, $165", out)
        limited = json.loads(self.ok("tasks", "--no-sync", "--json", "--limit", "1"))
        self.assertEqual((len(limited["rows"]), limited["tasks"]), (1, 2))
        other = json.loads(self.ok("tasks", "--no-sync", "--json", "--tool", "antigravity"))
        self.assertEqual(other["total"]["cost"], 2.0)

    def test_routing_shows_a_mismatch_in_plain_text(self):
        self.fill()
        self.assertIn("nothing to compare with", self.ok("routing", "--no-sync"))
        self.assertNotIn("MISMATCH", self.ok("routing", "--no-sync"))
        rows.definition(self.conn, "agent:searcher", mtime=self.now - 5000, model="haiku", effort="high")
        rows.definition(self.conn, "agent:unused", mtime=self.now - 5000, model="sonnet")
        rows.definition(self.conn, "default:main", mtime=self.now - 5000, model="sonnet", effort="high")
        with mock.patch.dict(os.environ, {"COLUMNS": "200"}):
            out = self.ok("routing", "--no-sync")
        self.assertEqual(out.splitlines()[0], "MISMATCH: searcher on laptop (claude): model in 1 of 1 runs, $150")
        self.assertRegex(out, r"searcher +haiku / high +claude-opus-5-6 / high +1 +\$150 +1 MISMATCH +1 match")
        self.assertRegex(out, r"laptop +claude +sonnet / high +\$13.35 +\$0.00 +\$13.35 +\$0.00 +100%")
        self.assertRegex(out, r"unused +agent +sonnet")

    def test_turns_say_how_many_are_not_in_the_median(self):
        self.fill()
        self.assertRegex(self.ok("turns", "--no-sync"), r"turns +1 +- +\$163 +\$163 +\$163 +0\n")
        prompt = rows.prompt(self.conn, ts=self.now - 50)
        rows.call(self.conn, ts=self.now - 50, root_prompt=prompt, model="mystery-1", cost=None)
        out = self.ok("turns", "--no-sync")
        self.assertRegex(out, r"median +p90 +unpriced\n")
        self.assertRegex(out, r"turns +2 +- +\$163 +\$163 +\$163 +1\n")

    def test_models_and_features_say_how_many_turns_have_no_price(self):
        self.fill()
        for flags in ("ultra_effort", ""):
            prompt = rows.prompt(self.conn, ts=self.now - 50, flags=flags)
            rows.call(self.conn, ts=self.now - 50, root_prompt=prompt, cost=None)
        out = self.ok("models", "--no-sync")
        self.assertRegex(out, r"turns +cost +median +p90 +unpriced ")
        self.assertRegex(out, r"claude-opus-5-6 +high +3 +\$163 +\$163 +\$163 +2 ")
        out = self.ok("features", "--no-sync")
        self.assertRegex(out, r"per turn +unpriced\n")
        self.assertRegex(out, r"\nultra_effort +2 +\$163 +100% +\$163 +1\n")
        self.assertRegex(out, r"without ultra_effort +1 +\$0.00 +- +- +1\n")

    def test_doctor_compares_costs_when_only_one_of_the_two_rows_has_a_session(self):
        self.fill()
        title = "Stored cost divided by the cost Claude Code reported"
        self.assertNotIn(title, self.ok("doctor", "--no-sync"))
        rows.thread(self.conn, "main-2", reported_cost=4.0)
        rows.agent(self.conn, "agent-2", parent="main-2", root_thread="main-2")
        rows.call(self.conn, thread="main-2", cost=3.0)
        rows.call(self.conn, thread="agent-2", cost=None)
        out = self.ok("doctor", "--no-sync")
        self.assertRegex(out, title + r"\nscope +sessions +median +p10 +p90 +no price\n"
                                      r"whole session +0 +- +- +- +1\nmain thread +1 +75% +75% +75% +0\n")
        self.conn.execute("UPDATE calls SET cost = NULL WHERE thread = 'main-2'")
        self.conn.commit()
        self.assertRegex(self.ok("doctor", "--no-sync"), r"main thread +0 +- +- +- +1\n")

    def test_a_session_with_rows_without_a_time_is_printed(self):
        self.fill()
        rows.prompt(self.conn, ts=None, text="prompt of an unknown time")
        rows.agent(self.conn, "agent-2")
        rows.call(self.conn, thread="agent-2", ts=None, model="claude-haiku-4-5")
        out = self.ok("session", "main-1", "--no-sync")
        self.assertRegex(out, r"\n +- +prompt of an unknown time")
        self.assertRegex(out, r"\n +- +searcher .*claude-haiku-4-5")

    def test_agents_show_the_other_models_of_a_mixed_run(self):
        self.fill()
        rows.call(self.conn, ts=self.now - 50, thread="agent-1", model="claude-haiku-4-5", cost=1.0)
        with mock.patch.dict(os.environ, {"COLUMNS": "200"}):
            out = self.ok("agents", "--no-sync")
        self.assertRegex(out, r"failed +mixed\n")
        self.assertRegex(out, r"searcher +claude-opus-5-6 +high +1 .* 1\n")
        self.assertRegex(out, r"also ran\n(.*\n)*?.*searcher .*claude-opus-5-6 .* claude-haiku-4-5\n")

    def test_routing_shows_how_many_runs_are_mixed(self):
        self.fill()
        rows.call(self.conn, ts=self.now - 50, thread="agent-1", model="claude-haiku-4-5", cost=1.0)
        with mock.patch.dict(os.environ, {"COLUMNS": "200"}):
            out = self.ok("routing", "--no-sync")
        self.assertRegex(out, r"used most +runs +cost +model +effort +mixed ")
        self.assertRegex(out, r"searcher +- +claude-opus-5-6 / high +1 +\$151 +- +- +1 ")

    def test_routing_dates_a_definition_from_when_it_came_into_force(self):
        self.fill()
        changed, in_force = self.now - 40 * 86400, self.now - 3 * 86400
        rows.definition(self.conn, "agent:searcher", mtime=changed, since=in_force, model="haiku")
        out = self.ok("routing", "--no-sync")
        self.assertRegex(out, r"searcher +agent +haiku +- +%s " % cli.clock(in_force))
        self.assertNotIn(cli.clock(changed), out)

    def test_module_runs_as_a_program(self):
        env = dict(os.environ, PYTHONPATH=SRC)
        done = subprocess.run([sys.executable, "-m", "agentledger", "--version"], env=env, stdout=subprocess.PIPE)
        self.assertEqual((done.returncode, done.stdout.decode().strip()),
                         (0, "agentledger " + agentledger.__version__))

    def test_version(self):
        with self.assertRaises(SystemExit) as caught, contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["--version"])
        self.assertEqual((caught.exception.code, out.getvalue()), (0, "agentledger %s\n" % agentledger.__version__))


class SyncTest(CliCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch("agentledger.sync.sync", return_value=[
            SyncResult("laptop", True, "ok", 1200, 1.25), SyncResult("buildbox", False, "unreachable")])
        self.sync = patcher.start()
        self.addCleanup(patcher.stop)

    def test_runs_when_no_machine_was_ever_tried(self):
        status, out, err = self.run_cli("summary")
        self.assertEqual((status, self.sync.call_count), (0, 1))
        self.assertIn("some minutes", err)
        self.assertIn("laptop: ok, 1,200 records, 1.2s\nbuildbox: unreachable, 0 records, 0.0s\n", err)
        self.assertNotIn("laptop", out)

    def test_runs_only_when_the_last_try_is_old(self):
        rows.machine(self.conn, "gone", last_try_at=self.now - 9000)  # no longer in the config
        rows.machine(self.conn, last_try_at=self.now - 9 * 60)
        self.ok("summary")
        self.sync.assert_not_called()
        self.conn.execute("UPDATE machines SET last_try_at = ?", (self.now - 11 * 60,))
        self.conn.commit()
        self.assertNotIn("some minutes", self.run_cli("summary")[2])
        self.assertEqual(self.sync.call_count, 1)
        self.assertEqual(self.sync.call_args[1]["only"], ["laptop"])

    def test_each_machine_is_judged_by_its_own_last_try(self):
        config.add_machine("buildbox", "buildbox")
        rows.machine(self.conn, last_try_at=self.now - 60)  # the login service reads this machine every 10 minutes
        self.ok("summary")
        self.assertEqual(self.sync.call_args[1]["only"], ["buildbox"], "never tried")
        rows.machine(self.conn, "buildbox", kind="ssh", target="buildbox", last_try_at=self.now - 11 * 60)
        self.ok("summary")
        self.assertEqual((self.sync.call_count, self.sync.call_args[1]["only"]), (2, ["buildbox"]))
        self.conn.execute("UPDATE machines SET last_try_at = ?", (self.now - 60,))
        self.conn.commit()
        self.ok("summary")
        self.assertEqual(self.sync.call_count, 2)
        config.add_machine("buildbox", "newbox")
        self.ok("summary")
        self.assertEqual((self.sync.call_count, self.sync.call_args[1]["only"]), (3, ["buildbox"]),
                         "the tries were made on another computer")

    def test_a_sync_that_did_not_finish_is_run_again_whatever_its_age(self):
        rows.machine(self.conn, last_try_at=self.now - 60)
        self.conn.execute("INSERT INTO meta (key, value) VALUES ('unfinished_sync', '1')")
        self.conn.commit()
        self.assertIn("did not finish", self.run_cli("summary", "--no-sync")[2])
        self.assertIn("The last sync did not finish", self.ok("doctor", "--no-sync"))
        self.sync.assert_not_called()
        self.ok("summary")
        self.assertEqual(self.sync.call_args[1]["only"], ["laptop"])

    def test_a_demo_store_is_shown_and_never_synced(self):
        self.conn.execute("INSERT INTO meta (key, value) VALUES ('demo', '1')")
        self.conn.commit()
        self.ok("summary")
        self.sync.assert_not_called()

    def test_a_sync_that_cannot_start_is_one_line(self):
        rows.machine(self.conn, last_try_at=self.now - 3600)
        self.sync.side_effect = ValueError("price override for 'm': a new model needs input")
        self.assertIn("a new model needs input", self.fails("sync"))
        self.assertIn("a new model needs input", self.fails("summary"))

    def test_what_a_sync_could_not_read_is_printed_under_its_machine(self):
        self.sync.return_value = [SyncResult("laptop", True, "ok", 5, 1.0, ["1 file not read: no zstd"])]
        self.assertEqual(self.ok("sync"), "laptop: ok, 5 records, 1.0s\n  1 file not read: no zstd\n")
        rows.machine(self.conn, notes='["1 file not read: no zstd"]')
        out = self.ok("doctor", "--no-sync")
        self.assertIn("Notes of the last sync. A read of every file tries again: agentledger sync --full\n"
                      "  laptop: 1 file not read: no zstd\n", out)
        self.assertEqual(json.loads(self.ok("doctor", "--no-sync", "--json"))["machines"][0]["notes"],
                         ["1 file not read: no zstd"])

    def test_no_sync_option(self):
        for command in REPORT_COMMANDS + ("overview", "doctor", "export calls"):
            self.ok(*command.split(), "--no-sync")
        self.sync.assert_not_called()

    def test_json_output_stays_clean(self):
        json.loads(self.ok("doctor", "--json"))
        self.assertEqual(self.sync.call_count, 1)

    def test_sync_command_reports_failure(self):
        config.add_machine("buildbox", "buildbox")
        status, out, _err = self.run_cli("sync", "--days", "3", "--full", "--machine", "buildbox")
        self.assertEqual(status, 1)
        self.assertIn("buildbox: unreachable", out)
        options = self.sync.call_args[1]
        self.assertEqual((options["only"], options["days"], options["full"]), (["buildbox"], 3, True))
        self.sync.return_value = self.sync.return_value[:1]
        self.assertEqual(self.run_cli("sync")[0], 0)

    def test_sync_rejects_an_unknown_machine(self):
        self.assertIn("other", self.fails("sync", "--machine", "other"))
        self.sync.assert_not_called()


class MachinesTest(CliCase):
    def test_add_list_remove(self):
        with mock.patch("agentledger.sync.check_machine", return_value=(True, "Python 3.12")) as check:
            self.assertIn("Reachable: Python 3.12", self.ok("machines", "add", "buildbox", "alex@buildbox"))
            self.assertEqual(check.call_args[0][1], "buildbox")
            self.assertEqual(check.call_args[0][0].machines, {"buildbox": "alex@buildbox"})
            doctor = json.loads(self.ok("doctor", "--no-sync", "--json"))
        self.assertEqual(doctor["checks"], [{"machine": "buildbox", "ok": True, "detail": "Python 3.12"}])
        self.assertRegex(self.ok("machines", "list"), r"buildbox +ssh +alex@buildbox")
        self.ok("machines", "remove", "buildbox")
        self.assertNotIn("buildbox", self.ok("machines"))
        self.fails("machines", "remove", "buildbox")

    def test_add_refuses_bad_values(self):
        self.assertIn("ssh target", self.fails("machines", "add", "buildbox", "two words"))
        self.assertIn("name", self.fails("machines", "add", "mirror1", "host"))
        self.assertIn("this machine", self.fails("machines", "add", "laptop", "host"))
        self.assertEqual(config.load().machines, {})


class PricesCommandTest(CliCase):
    def cost(self):
        return json.loads(self.ok("summary", "--no-sync", "--json"))["totals"]["cost"]

    def test_set_prices_the_stored_calls_and_unset_takes_it_back(self):
        rows.call(self.conn, ts=self.now - 60, model="mystery-1-high", in_tok=1_000_000, cr_tok=2_000_000,
                  out_tok=1_000_000, cost=None)
        self.assertEqual(self.cost(), 0.0)
        out = self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9")
        self.assertIn("Stored calls with such a model id: 1.", out)
        self.assertRegex(out, r"(?m)^Not given: cache read 3 \(the input rate\); cache write 3 \(the input rate\); ")
        self.assertEqual(self.cost(), 3 + 2 * 3 + 9)
        self.assertRegex(self.ok("prices"), r"mystery-1 +3 +9 +3 +3 ")
        self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9", "--cache-read", "0.5")
        self.assertEqual(self.cost(), 3 + 2 * 0.5 + 9)
        self.ok("prices", "unset", "mystery-1")
        self.assertEqual((self.cost(), config.load().prices), (0.0, {}))
        self.assertIn("mystery-1", self.fails("prices", "unset", "mystery-1"))

    def test_a_price_set_while_a_sync_runs_takes_effect_at_the_next_sync(self):
        rows.call(self.conn, ts=self.now - 60, model="mystery-1", in_tok=1_000_000, out_tok=0, cost=None)
        rates = ("prices", "set", "mystery-1", "--input", "3", "--output", "9")
        with open(str(self.home / "ledger.db") + ".lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("A sync is running.", self.ok(*rates))
            self.assertEqual((self.cost(), config.load().prices["mystery-1"]["input"]), (0.0, 3.0))
            self.assertIn("A sync is running.", self.ok("prices", "unset", "mystery-1"))
        self.assertNotIn("A sync is running.", self.ok(*rates))
        self.assertEqual(self.cost(), 3.0)

    def test_set_names_the_tiered_models_that_the_price_is_not_used_for(self):
        for model in ["mystery-1", "mystery-1-b-tiered", "other-tiered"] + ["mystery-1-a-tiered"] * 2:
            rows.call(self.conn, ts=self.now - 60, model=model, cost=None)
        out = self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9")
        self.assertEqual(out.splitlines()[1],
                         "Not used for mystery-1-a-tiered (2 calls), mystery-1-b-tiered (1 call): "
                         'a model id with "-tiered" needs its own price.')
        self.assertNotIn("Not used", self.ok("prices", "set", "mystery-1-a-tiered", "--input", "1", "--output", "2"))

    def test_set_takes_the_prefix_literally_when_it_names_the_tiered_models(self):
        for model in ("a_%-tiered", "axy-tiered"):
            rows.call(self.conn, ts=self.now - 60, model=model, cost=None)
        out = self.ok("prices", "set", "a_%", "--input", "3", "--output", "9")
        self.assertIn('\nNot used for a_%-tiered (1 call): a model id', out)

    def test_every_rate_reaches_the_config(self):
        out = self.ok("prices", "set", "m", "--input", "1", "--output", "2", "--cache-read", "3", "--cache-write", "4",
                      "--cache-write-1h", "5", "--long-over", "6", "--long-in-mult", "7", "--long-out-mult", "8",
                      "--fast-mult", "9")
        self.assertEqual(config.load().prices, {"m": {key: float(n) for n, key in enumerate(config.PRICE_KEYS, 1)}})
        self.assertNotIn("Not given", out)

    def test_bad_requests_change_nothing(self):
        before = (self.home / "config.ini").read_text(encoding="utf-8")
        rates = ("--input", "1", "--output", "2")
        self.assertIn("prefix", self.fails("prices", "set", "a\n[machine:evil]", *rates))
        self.assertIn("prefix", self.fails("prices", "set", "", *rates))
        self.assertIn("input", self.fails("prices", "set", "a", "--input", "-1", "--output", "2"))
        self.assertIn("output", self.fails("prices", "set", "a", "--input", "1", "--output", "nan"))
        self.assertIn("go together", self.fails("prices", "set", "a", "--long-over", "9", *rates))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            cli.main(["prices", "set", "a", "--input", "1"])
        self.assertEqual((self.home / "config.ini").read_text(encoding="utf-8"), before)

    def test_doctor_says_how_to_set_a_price(self):
        rows.call(self.conn, ts=self.now - 60, model="mystery-1", cost=None)
        self.assertIn("agentledger prices set MODEL --input N --output N --cache-read N",
                      self.ok("doctor", "--no-sync"))


class SignalTest(CliCase):
    def end(self, name, mode):
        done = subprocess.run([sys.executable, "-B", "-c", SIGNAL_PROGRAM, SRC, name, mode], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=30)
        return done.returncode, os.path.exists(done.stdout.decode("utf-8").strip())

    @unittest.skipUnless(os.name == "posix", "needs POSIX signals")
    def test_a_signal_ends_the_program_at_once_and_removes_what_a_sync_read(self):
        self.assertEqual(self.end("SIGTERM", "handled"), (128 + 15, False))
        self.assertEqual(self.end("SIGHUP", "handled"), (128 + 1, False))
        self.assertEqual(self.end("SIGTERM", "default"), (-15, True), "the test must show the problem")

    def test_only_the_program_sets_signal_handlers(self):
        with mock.patch.object(cli, "end_on_signals") as install:
            self.ok("prices")
            install.assert_not_called()
            with mock.patch.object(sys, "argv", ["agentledger", "prices"]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(), 0)
            install.assert_called_once_with()


class PriceChangeTest(CliCase):
    """A price change has two steps. An end between them must not leave old costs under new prices unnoticed."""

    def setUp(self):
        super().setUp()
        rows.call(self.conn, ts=self.now - 60, model="mystery-1", in_tok=1_000_000, cost=None)

    def unfinished(self):
        from agentledger import sync
        return sync.unfinished(self.conn)

    def test_a_change_that_stops_before_the_costs_is_marked_until_they_are_computed(self):
        from agentledger import derive
        with mock.patch.object(derive, "derive", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertIn("disk I/O error", self.fails("prices", "set", "mystery-1", "--input", "3", "--output", "9"))
        self.assertTrue(self.unfinished())
        self.assertIsNone(self.conn.execute("SELECT cost FROM calls").fetchone()[0])
        self.assertIn("did not finish", self.run_cli("summary", "--no-sync")[2])
        self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9")
        self.assertFalse(self.unfinished())
        self.assertAlmostEqual(self.conn.execute("SELECT cost FROM calls").fetchone()[0], 3.0, places=2)

    def test_the_mark_is_set_before_the_prices_change(self):
        from agentledger import prices
        seen = []
        real = prices.load_prices

        def load(conn, overrides=None):
            seen.append(self.unfinished())
            return real(conn, overrides)

        with mock.patch.object(prices, "load_prices", load):
            self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9")
        self.assertEqual((seen, self.unfinished()), ([True], False))

    def test_prices_that_cannot_be_used_leave_no_mark(self):
        with open(self.home / "config.ini", "a", encoding="utf-8") as handle:
            handle.write("\n[price:other-model]\ninput = 1\n")
        self.assertIn("output", self.fails("prices", "set", "mystery-1", "--input", "3", "--output", "9"))
        self.assertFalse(self.unfinished())

    def test_a_model_of_another_price_list_is_not_counted_for_the_plain_prefix(self):
        rows.call(self.conn, ts=self.now - 50, model="mystery-1-tiered", cost=None)
        self.assertIn("Stored calls with such a model id: 1.",
                      self.ok("prices", "set", "mystery-1", "--input", "3", "--output", "9"))
        self.assertEqual(self.conn.execute("SELECT count(cost) FROM calls").fetchone()[0], 1)
        self.assertIn("Stored calls with such a model id: 1.",
                      self.ok("prices", "set", "mystery-1-tiered", "--input", "1", "--output", "2"))
        self.assertEqual(self.conn.execute("SELECT count(cost) FROM calls").fetchone()[0], 2)


class ServiceCommandTest(CliCase):
    def test_install_shows_the_file_the_address_and_the_way_back(self):
        path = self.home / "job.plist"
        path.write_text("<plist>content</plist>", encoding="utf-8")
        with mock.patch("agentledger.service.install", return_value=path) as install:
            out = self.ok("service", "install", "--port", "9000")
        install.assert_called_once_with(9000)
        for part in (str(path), "<plist>content</plist>", "http://127.0.0.1:9000/", "agentledger service remove"):
            self.assertIn(part, out)

    def test_status_and_remove(self):
        state = {"installed": True, "loaded": True, "running": True, "pid": 42, "path": "/x.plist"}
        with mock.patch("agentledger.service.status", return_value=state):
            self.assertEqual(self.ok("service", "status"),
                             "Installed: yes (/x.plist)\nLoaded: yes\nRunning: yes, process 42\n")
            self.assertEqual(self.ok("service"), self.ok("service", "status"))
        with mock.patch("agentledger.service.remove", side_effect=[True, False]):
            self.assertIn("Removed", self.ok("service", "remove"))
            self.assertIn("not installed", self.ok("service", "remove"))

    def test_a_refusal_is_one_line(self):
        with mock.patch("agentledger.service.install", side_effect=service.ServiceError("needs macOS")):
            self.assertIn("needs macOS", self.fails("service", "install"))


class OutputTest(CliCase):
    def test_export_calls_as_csv(self):
        self.fill()
        table = list(csv.DictReader(io.StringIO(self.ok("export", "calls", "--no-sync"))))
        self.assertEqual(len(table), 4)
        self.assertEqual({row["role"] for row in table}, {"main", "sub"})
        self.assertEqual({row["session"] for row in table}, {"main-1"})
        self.assertEqual(table[0]["cost"], "12.345")

    def test_export_to_a_private_file(self):
        self.fill()
        target = self.home / "turns.json"
        self.assertEqual(self.ok("export", "turns", "--no-sync", "--format", "json", "--out", str(target)), "")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))[0]["flags"], ["ultra_effort"])
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_export_replaces_a_file_that_others_can_read(self):
        self.fill()
        target = self.home / "turns.json"
        target.write_text("old", encoding="utf-8")
        target.chmod(0o644)
        self.ok("export", "turns", "--no-sync", "--format", "json", "--out", str(target))
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))[0]["flags"], ["ultra_effort"])
        self.assertEqual([path.name for path in self.home.iterdir() if path.name.startswith(".")], [])

    def test_export_replaces_a_link_and_does_not_write_through_it(self):
        self.fill()
        other = self.home / "other.txt"
        other.write_text("keep", encoding="utf-8")
        other.chmod(0o644)
        link = self.home / "link.json"
        link.symlink_to(other)
        self.ok("export", "turns", "--no-sync", "--format", "json", "--out", str(link))
        self.assertEqual((other.read_text(encoding="utf-8"), other.stat().st_mode & 0o777), ("keep", 0o644))
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(link.read_text(encoding="utf-8"))[0]["flags"], ["ultra_effort"])

    def test_export_that_cannot_be_written_leaves_no_file(self):
        self.fill()
        target = self.home / "no-such-folder" / "turns.json"
        self.assertIn("no-such-folder", self.fails("export", "turns", "--no-sync", "--out", str(target)))
        with mock.patch.object(cli.os, "replace", side_effect=PermissionError("not allowed")):
            self.assertIn("not allowed", self.fails("export", "turns", "--no-sync", "--out", str(self.home / "t.csv")))
        self.assertEqual([path.name for path in self.home.iterdir() if "t.csv" in path.name], [])

    def test_csv_cells_are_plain_text_for_a_terminal_and_a_spreadsheet(self):
        cells = {"a": "=1+1", "b": "\x1b[2Jtitle\tx\r\ny", "c": -5, "d": ["-x", "y"], "e": "+1", "f": "@x",
                 "g": "ok-1 =2", "h": None, "i": -1.5, "j": "\u202e=abc", "k": "\t=1"}
        table = cli._csv([cells])
        self.assertEqual(table.count("\n"), 2)
        self.assertEqual(next(csv.DictReader(io.StringIO(table))), {
            "a": "'=1+1", "b": " [2Jtitle x  y", "c": "-5", "d": "'-x,y", "e": "'+1", "f": "'@x", "g": "ok-1 =2",
            "h": "", "i": "-1.5", "j": "' =abc", "k": "' =1"})

    def test_export_has_no_default_limit(self):
        for number in range(60):
            rows.call(self.conn, ts=self.now - 60, thread="main-%d" % number)
        out = self.ok("export", "sessions", "--no-sync")
        self.assertEqual(len(out.splitlines()), 61)

    def test_prices_shows_the_stored_table(self):
        rows.price(self.conn, "claude-", source="example.com")
        rows.price(self.conn, "gpt-", long_over=272_000, long_in_mult=2, long_out_mult=1.5)
        out = self.ok("prices")
        self.assertRegex(out, r"claude- +4 +20 ")
        self.assertRegex(out, r"gpt- .*over 272.0k: in x2, out x1.5")
        self.assertIn("As of 2026-12-22: example.com\n", out)
        self.assertEqual(json.loads(self.ok("prices", "--json"))["prices"][0]["pattern"], "claude-")

    def test_html_and_serve(self):
        self.fill()
        server = types.ModuleType("agentledger.server")
        server.render_page = lambda data: "<p>%d days</p>" % data["meta"]["days"]
        server.serve = mock.Mock()
        with mock.patch.dict(sys.modules, {"agentledger.server": server}), \
                mock.patch.object(agentledger, "server", server, create=True), \
                mock.patch("webbrowser.open") as browser:
            path = self.ok("html", "--no-sync").strip()
            self.assertEqual(Path(path).resolve(), (self.home / "dashboard.html").resolve())
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "<p>7 days</p>")
            browser.assert_not_called()
            self.ok("html", "--no-sync", "--days", "30", "--out", str(self.home / "page.html"), "--open")
            self.assertEqual((self.home / "page.html").read_text(encoding="utf-8"), "<p>30 days</p>")
            self.assertEqual(browser.call_count, 1)
            self.ok("serve", "--port", "9000", "--no-open")
        server.serve.assert_called_once_with(port=9000, open_browser=False)

    def test_store_error_is_one_line(self):
        with mock.patch("agentledger.store.connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertIn("locked", self.fails("summary", "--no-sync"))

    def test_broken_pipe_closes_devnull_descriptor(self):
        read_fd, write_fd = cli.os.pipe()
        self.addCleanup(cli.os.close, read_fd)
        self.addCleanup(cli.os.close, write_fd)
        opened, closed = [], []
        real_open, real_close = cli.os.open, cli.os.close

        def spy_open(path, flags, *args):
            fd = real_open(path, flags, *args)
            if path == cli.os.devnull:
                opened.append(fd)
            return fd

        def spy_close(fd):
            closed.append(fd)
            return real_close(fd)

        with mock.patch.object(cli, "_cmd_prices", side_effect=BrokenPipeError), \
                mock.patch.object(sys.stdout, "fileno", return_value=write_fd), \
                mock.patch.object(cli.os, "open", spy_open), \
                mock.patch.object(cli.os, "close", spy_close):
            self.assertEqual(cli.main(["prices"]), 0)
        self.assertEqual(len(opened), 1)
        self.assertIn(opened[0], closed)


if __name__ == "__main__":
    unittest.main()
