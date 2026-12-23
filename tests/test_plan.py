import _path  # noqa: F401
import contextlib
import datetime
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import _rows as rows
import make_fixtures as fx
from _rows import DAY, NOW
from agentledger import collector, config, plan, reports, store, sync

WEEK = 7 * DAY
ENDS = 60.0 * round((NOW + 2 * DAY) / 60)
FAKE_CLAUDE = """#!/bin/sh
echo "$PWD|$*" >> "$FAKE_CLAUDE_LOG"
printf '%s' "$FAKE_CLAUDE_ANSWER"
exit "${FAKE_CLAUDE_EXIT:-0}"
"""


def reading(used, ts, ends=ENDS, tool="codex", scope=None, window_min=10080, plan_type=None):
    name = "weekly" + (", " + scope if scope else "")
    return {"k": "limit", "tool": tool, "id": "%s:%d:%.3f" % (name, ends, ts), "name": name, "scope": scope,
            "plan": plan_type, "window_min": window_min, "used": used, "resets_at": ends, "ts": ts, "mirror": None,
            "src_ts": ts}


class CollectorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def records(self):
        found = list(collector.collect(home=str(self.home)))
        return [r for r in found if r["k"] == "limit"], found[-1]["warnings"]

    def codex(self, *limits, at=1_767_600_000):
        """A rollout with one ``token_count`` event per entry, one minute apart."""
        lines = [{"timestamp": fx_time(at + 60 * index), "type": "event_msg",
                  "payload": {"type": "token_count", "info": None, "rate_limits": given}}
                 for index, given in enumerate(limits)]
        path = self.home / ".codex" / "sessions" / ("rollout-2026-01-05T10-00-00-%s.jsonl" % fx.CODEX_MAIN)
        fx.write_lines(str(path), lines)

    def claude(self, content):
        path = self.home / ".claude.json"
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def test_codex_keeps_each_change_and_the_last_reading(self):
        def given(used, ends=1_768_000_000):
            return {"limit_id": "codex", "plan_type": "pro", "secondary": None,
                    "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": ends}}
        self.codex(given(4.0), given(4.0), given(4.0, 1_768_000_001), given(5.0), given(5.0), given(5.0), None)
        found, _ = self.records()
        self.assertEqual([(r["used"], (r["ts"] - 1_767_600_000) / 60) for r in found], [(4, 0), (4, 2), (5, 3), (5, 5)])
        self.assertEqual({(r["name"], r["scope"], r["plan"], r["window_min"], r["resets_at"]) for r in found},
                         {("weekly", None, "pro", 10080, 1_768_000_020.0)})

    def test_codex_two_windows_and_another_limit(self):
        self.codex({"limit_id": "codex", "primary": {"used_percent": 9, "window_minutes": 300, "resets_at": 1767610000},
                    "secondary": {"used_percent": 3, "window_minutes": 10080, "resets_at": 1768000000}},
                   {"limit_id": "codex_spark", "limit_name": "Spark",
                    "primary": {"used_percent": 1, "window_minutes": 10080, "resets_at": 1768000000}},
                   {"primary": {"used_percent": "x", "window_minutes": 300, "resets_at": 1767610000}, "secondary": 3})
        found, _ = self.records()
        self.assertEqual({(r["name"], r["scope"], r["used"]) for r in found},
                         {("5 hours", None, 9), ("weekly", None, 3), ("weekly, Spark", "Spark", 1)})

    def test_claude_reads_the_usage_part_only(self):
        self.claude({"oauthAccount": {"emailAddress": "alex@example.com"}, "cachedUsageUtilization": {
            "accountUuid": "private-id", "fetchedAtMs": 1_767_600_000_000, "utilization": {
                "five_hour": None,
                "seven_day": {"utilization": 12, "utilization_precise": 12.4,
                              "resets_at": "2026-01-08T06:59:59.7+00:00"},
                "limits": [
                    {"group": "weekly", "kind": "weekly_all", "percent": 12, "scope": None,
                     "resets_at": "2026-01-08T06:59:59.7+00:00"},
                    {"group": "weekly", "kind": "weekly_scoped", "percent": 31, "percent_precise": None,
                     "scope": {"model": {"display_name": "Fable"}}, "resets_at": "2026-01-08T07:00:00.2+00:00"}]}}})
        found, warnings = self.records()
        self.assertEqual([(r["name"], r["scope"], r["used"], r["ts"]) for r in found],
                         [("weekly", None, 12.4, 1_767_600_000.0), ("weekly, Fable", "Fable", 31, 1_767_600_000.0)])
        self.assertEqual(len({r["resets_at"] for r in found}), 1)
        self.assertEqual(warnings, [])
        text = json.dumps(list(collector.collect(home=str(self.home))))
        self.assertNotIn("alex@example.com", text)
        self.assertNotIn("private-id", text)

    def test_a_bad_claude_file_gives_a_warning_without_its_content(self):
        for content in ('{"key": "secret-text', "[1, 2]", '{"cachedUsageUtilization": [1]}',
                        '{"cachedUsageUtilization": {"fetchedAtMs": 5, "utilization": {"seven_day": 4, "limits": 1}}}'):
            with self.subTest(content=content):
                path = self.claude(content)
                found, warnings = self.records()
                self.assertEqual(found, [])
                self.assertEqual(warnings, ["plan limits not read: %s" % path] if "secret" in content else [])


def fx_time(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class PlanCase(unittest.TestCase):
    def setUp(self):
        self.conn = rows.new_store()
        self.addCleanup(self.conn.close)

    def add(self, *records, machine="laptop"):
        hello = {"k": "hello", "schema": store.RECORD_SCHEMA, "collector": "t", "now": NOW, "py": "3"}
        result = store.ingest(self.conn, machine, [hello, *records, {"k": "bye", "files": 0, "warnings": []}])
        self.assertEqual((result.complete, result.warnings), (True, []))


class PlanTest(PlanCase):
    def test_current_limit_uses_the_newest_reading_of_all_machines(self):
        self.add(reading(20, NOW - DAY))
        self.add(reading(50, NOW - 60, plan_type="pro"), machine="buildbox")
        data = plan.plan(self.conn, NOW)
        self.assertEqual(len(data["limits"]), 1)
        row = data["limits"][0]
        self.assertEqual((row["used"], row["plan"], row["ended"], row["old"]), (0.5, "pro", False, False))
        self.assertAlmostEqual(row["elapsed"], 5 / 7, places=3)
        self.assertAlmostEqual(row["at_reset"], 0.7, places=2)
        self.assertIsNone(row["full_at"])
        self.assertEqual(data["past"], [])

    def test_a_pace_above_the_limit_says_when_it_is_full(self):
        self.add(reading(80, ENDS - WEEK / 2))
        row = plan.plan(self.conn, ENDS - WEEK / 2)["limits"][0]
        self.assertAlmostEqual(row["at_reset"], 1.6)
        self.assertAlmostEqual(row["full_at"], ENDS - WEEK + WEEK / 2 / 0.8, delta=1)

    def test_no_pace_early_in_a_window(self):
        self.add(reading(3, ENDS - WEEK + 600))
        row = plan.plan(self.conn, ENDS - WEEK + 700)["limits"][0]
        self.assertEqual((row["used"], row["at_reset"], row["full_at"]), (0.03, None, None))

    def test_an_ended_window_has_no_current_use(self):
        self.add(reading(64, ENDS - DAY))
        data = plan.plan(self.conn, ENDS + DAY)
        row = data["limits"][0]
        self.assertEqual((row["ended"], row["used"], row["at_reset"]), (True, None, None))
        self.assertEqual([(past["used"], past["at_least"]) for past in data["past"]], [(0.64, True)])

    def test_past_windows_give_the_highest_use(self):
        old = ENDS - WEEK
        self.add(reading(90, old - DAY, old), reading(97, old - 3600, old + 60), reading(5, NOW, ENDS),
                 reading(0, old - 2 * WEEK - 60, old - 2 * WEEK))
        data = plan.plan(self.conn, NOW)
        self.assertEqual(data["limits"][0]["used"], 0.05)
        self.assertEqual([(past["used"], past["at_least"]) for past in data["past"]], [(0.97, False)])

    def test_a_window_that_was_reset_early_ends_at_the_next_one(self):
        early = NOW - DAY
        for ts in (early - 60, early + 60):
            rows.call(self.conn, ts=ts, tool="codex", cost=3.0)
        self.add(reading(55, early - 600), reading(2, early + 60, early + WEEK))
        data = plan.plan(self.conn, NOW)
        self.assertEqual([(row["used"], row["cost"]) for row in data["limits"]], [(0.02, 3.0)])
        self.assertEqual([tuple(row[key] for key in ("end", "early", "used", "at_least", "cost"))
                          for row in data["past"]], [(early, True, 0.55, False, 3.0)])

    def test_cost_is_of_the_tool_the_window_and_the_model_of_the_limit(self):
        for model, ts, cost in (("claude-fable-5-2", NOW - 60, 4.0), ("claude-opus-5-6", NOW - 60, 2.0),
                                ("claude-opus-5-6", ENDS - WEEK - 60, 50.0), ("mystery", NOW - 60, None)):
            rows.call(self.conn, ts=ts, model=model, cost=cost)
        self.add(reading(10, NOW, tool="claude"), reading(20, NOW, tool="claude", scope="Fable"), reading(1, NOW))
        data = plan.plan(self.conn, NOW)
        self.assertEqual({(r["tool"], r["name"]): (r["cost"], r["unpriced_calls"]) for r in data["limits"]},
                         {("claude", "weekly"): (6.0, 1), ("claude", "weekly, Fable"): (4.0, 0),
                          ("codex", "weekly"): (0.0, 0)})
        self.assertEqual({r["tool"] for r in plan.plan(self.conn, NOW, tool="codex")["limits"]}, {"codex"})


class AdviceTest(PlanCase):
    """The rules of DESIGN 8.4, each with its border."""

    def advice(self, now=NOW):
        return [(row["label"], row["state"]) for row in plan.plan(self.conn, now)["advice"]]

    def state(self, used, left, length=WEEK, read=60.0, calls=0):
        """The state of one limit with ``left`` seconds to its reset."""
        with contextlib.closing(rows.new_store()) as conn:
            self.conn = conn
            for _ in range(calls):
                rows.call(conn, ts=NOW - 1, tool="codex")
            self.add(reading(used, NOW - read, NOW + left, window_min=length / 60))
            return plan.plan(conn, NOW)["limits"][0]["state"]

    def test_state_and_its_borders(self):
        for wanted, given in (
                ("tight", dict(used=90, left=60)), ("room", dict(used=89, left=60)),
                ("fast", dict(used=60, left=WEEK / 2)), ("room", dict(used=50, left=WEEK / 2)),
                ("room", dict(used=49, left=WEEK * 0.9)), ("fast", dict(used=50, left=WEEK * 0.9)),
                ("expiring", dict(used=70, left=DAY - 60)), ("room", dict(used=71, left=DAY - 60)),
                ("room", dict(used=70, left=DAY + 60)),
                ("room", dict(used=10, left=3600, length=5 * 3600.0)),
                ("unknown", dict(used=10, left=-60)),
                ("unknown", dict(used=10, left=3 * DAY, read=DAY, calls=1)),
                ("room", dict(used=10, left=3 * DAY, read=DAY)),
                ("room", dict(used=10, left=3 * DAY, read=3600, calls=1)),
                ("tight", dict(used=95, left=3 * DAY, read=DAY, calls=1))):
            with self.subTest(**given):
                self.assertEqual(self.state(**given), wanted)

    def test_the_pace_goes_on_while_nothing_is_used(self):
        self.add(reading(60, ENDS - WEEK / 2))
        self.assertAlmostEqual(plan.plan(self.conn, ENDS - WEEK / 4)["limits"][0]["at_reset"], 0.8)
        rows.call(self.conn, ts=ENDS - WEEK / 2 + 60, tool="codex")
        self.assertAlmostEqual(plan.plan(self.conn, ENDS - WEEK / 4)["limits"][0]["at_reset"], 1.2)

    def test_order(self):
        self.add(reading(20, NOW, NOW + 3 * DAY), reading(95, NOW, NOW + DAY, tool="claude", scope="Fable"),
                 reading(10, NOW, NOW + 7200, tool="antigravity", scope="Gemini"),
                 reading(10, NOW, NOW + 3600, tool="antigravity", scope="GPT"),
                 reading(1, NOW, NOW + 3 * DAY, tool="claude"))
        self.assertEqual(self.advice(), [
            ("antigravity, GPT", "expiring"), ("antigravity, Gemini", "expiring"), ("claude", "room"),
            ("codex", "room"), ("claude, Fable", "tight")])

    def test_a_tight_limit_of_the_whole_tool_holds_the_others_back(self):
        short = dict(reading(97, NOW, NOW + 3600, tool="claude", window_min=300), name="5 hours", id="s")
        self.add(short, reading(10, NOW, tool="claude"), reading(10, NOW, tool="claude", scope="Fable"),
                 reading(10, NOW))
        self.assertEqual(self.advice(), [("codex", "room"), ("claude, 5 hours", "tight"), ("claude", "tight"),
                                         ("claude, Fable", "tight")])
        text = {row["label"]: row["text"] for row in plan.plan(self.conn, NOW)["advice"]}
        self.assertIn('held back by the limit "5 hours"', text["claude"])

    def test_a_fast_pace_holds_nothing_back(self):
        short = dict(reading(60, NOW, NOW + 4 * 3600, tool="claude", window_min=300), name="5 hours", id="s")
        self.add(short, reading(10, NOW, tool="claude"))
        self.assertEqual(self.advice(), [("claude", "room"), ("claude, 5 hours", "fast")])

    def test_one_model_has_no_more_left_than_the_tool(self):
        self.add(reading(85, NOW, NOW + 20 * 3600, tool="claude"),
                 reading(10, NOW, NOW + 20 * 3600, tool="claude", scope="Fable"))
        row = next(row for row in plan.plan(self.conn, NOW)["advice"] if row["scope"])
        self.assertEqual(row["state"], "room")
        self.assertIn('90% unused, but only 15% of the limit "weekly"', row["text"])

    def test_a_session_that_is_behind_does_not_lower_the_use(self):
        self.add(reading(99, NOW - 120))
        self.add(reading(76, NOW - 60), machine="buildbox")
        self.assertEqual(plan.plan(self.conn, NOW)["limits"][0]["used"], 0.99)

    def test_a_window_that_has_not_started_does_not_end_the_current_one(self):
        self.add(reading(95, NOW, NOW + 120), reading(1, NOW + 180, NOW + 180 + WEEK))
        self.assertEqual(plan.plan(self.conn, NOW)["limits"][0]["used"], 0.95)

    def test_a_past_window_without_a_late_reading_is_not_known(self):
        self.add(reading(85, ENDS - WEEK - 2 * DAY, ENDS - WEEK), reading(5, NOW))
        self.assertEqual([(row["full"], row["windows"], row["unsure"])
                          for row in plan.plan(self.conn, NOW)["reached"]], [(0, 1, 1)])

    def test_a_bad_limit_of_a_machine_is_refused_and_a_name_is_printable(self):
        good = dict(reading(9, NOW), name="weekly\x1b]52;c;x\x07")
        bad = [dict(good, id="b%d" % index, **change) for index, change in enumerate((
            {"name": None}, {"name": "\x00"}, {"tool": "run this"}, {"window_min": None}, {"window_min": 10 ** 9}))]
        hello = {"k": "hello", "schema": store.RECORD_SCHEMA, "collector": "t", "now": NOW, "py": "3"}
        result = store.ingest(self.conn, "buildbox", [hello, good, *bad, {"k": "bye", "files": 0, "warnings": []}])
        self.assertTrue(result.complete)
        self.assertEqual([tuple(row) for row in self.conn.execute("SELECT tool, name FROM limits")],
                         [("codex", "weekly]52;c;x")])

    def test_a_tight_limit_of_one_model_holds_no_other_back(self):
        self.add(reading(97, NOW, tool="claude", scope="Fable"), reading(10, NOW, tool="claude"))
        self.assertEqual(self.advice(), [("claude", "room"), ("claude, Fable", "tight")])

    def test_how_often_a_limit_was_reached(self):
        self.add(reading(100, ENDS - WEEK - DAY, ENDS - WEEK), reading(99, ENDS - 2 * WEEK - 60, ENDS - 2 * WEEK),
                 reading(5, NOW))
        self.assertEqual(plan.plan(self.conn, NOW)["reached"],
                         [{"tool": "codex", "name": "weekly", "full": 1, "windows": 2, "unsure": 0}])

    def test_what_used_a_limit(self):
        for index, (model, ts, cost) in enumerate((
                ("claude-fable-5-2", NOW - 60, 3.0), ("claude-fable-5-2", NOW - 60, 1.0),
                ("claude-opus-5-6", NOW - 60, 50.0), ("claude-fable-5-2", ENDS - WEEK - 60, 50.0))):
            rows.thread(self.conn, "t%d" % index, title="title %d" % index)
            rows.call(self.conn, thread="t%d" % index, ts=ts, model=model, cost=cost)
        self.add(reading(10, NOW, tool="claude", scope="Fable"))
        users = reports.plan_limits(self.conn, NOW)["limits"][0]["users"]
        self.assertEqual([(row["title"], row["share"]) for row in users["sessions"]],
                         [("title 0", 0.75), ("title 1", 0.25)])
        self.assertEqual(sum(row["share"] for row in users["tasks"]), 1.0)
        self.assertEqual(users["agents"], [])


class NotifyTest(PlanCase):
    def setUp(self):
        super().setUp()
        self.shown = []

    def notify(self, now=NOW, works=True):
        def show(title, words):
            self.shown.append(title)
            return works
        return plan.notify(self.conn, now, show)

    def test_once_per_window_and_state(self):
        self.add(reading(40, NOW, NOW + DAY - 60))
        self.assertEqual((self.notify(), self.notify(NOW + 600)), (1, 0))
        self.add(reading(92, NOW + 1200, NOW + DAY - 30))
        self.assertEqual((self.notify(NOW + 1200), self.notify(NOW + 1800)), (1, 0))
        self.add(reading(95, NOW + 2 * DAY, NOW + DAY + WEEK))
        self.assertEqual(self.notify(NOW + 2 * DAY), 1)
        self.assertEqual(self.shown, ["codex: resets soon", "codex: tight", "codex: tight"])

    def test_a_fast_pace_and_90_percent_are_two_warnings(self):
        for used, ts in ((20, NOW), (55, NOW + 3600), (70, NOW + 7200), (91, NOW + DAY)):
            self.add(reading(used, ts, NOW + 6 * DAY))
            self.notify(ts)
        self.assertEqual(self.shown, ["codex: fast pace", "codex: tight"])

    def test_room_and_limits_that_are_only_held_back_say_nothing(self):
        self.add(reading(10, NOW), reading(97, NOW, tool="claude"), reading(10, NOW, tool="claude", scope="Fable"))
        self.notify()
        self.assertEqual(self.shown, ["claude: tight"])

    def test_what_could_not_be_shown_is_tried_again(self):
        self.add(reading(97, NOW))
        self.assertEqual((self.notify(works=False), self.notify()), (0, 1))

    def test_a_damaged_memory_does_not_stop_it(self):
        self.add(reading(97, NOW))
        for value in ("{", "[]", '{"a": "x"}'):
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('plan_notified', ?)", (value,))
            with self.subTest(value=value):
                self.assertEqual(self.notify(), 1)

    def test_texts_are_arguments_and_never_script(self):
        with mock.patch.object(plan.sys, "platform", "darwin"), mock.patch.object(plan.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(plan._show('a" & quit', "b"))
            given = run.call_args[0][0]
            self.assertEqual(given[-2:], ['agentledger, a" & quit', "b"])
            self.assertNotIn("quit", " ".join(given[:-2]))
            self.assertTrue(plan._show("a\0b", "c\x1b"))
            self.assertEqual(run.call_args[0][0][-2:], ["agentledger, ab", "c"])
            run.side_effect = OSError
            self.assertFalse(plan._show("a", "b"))
        with mock.patch.object(plan.sys, "platform", "linux"), mock.patch.object(plan.subprocess, "run") as run:
            self.assertFalse(plan._show("a", "b"))
            run.assert_not_called()


class OldStoreTest(unittest.TestCase):
    def test_a_store_without_the_table_gets_it_and_keeps_its_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "ledger.db"
            conn = store.connect(file)
            rows.call(conn, ts=NOW)
            conn.execute("DROP TABLE limits")
            conn.commit()
            conn.close()
            conn = store.connect(file)
            self.addCleanup(conn.close)
            self.assertEqual(conn.execute("SELECT count(*) FROM limits").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM calls").fetchone()[0], 1)


@unittest.skipUnless(os.name == "posix", "needs a POSIX shell")
class RefreshTest(PlanCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "bin").mkdir()
        for name in ("claude", "agy"):
            fake = self.root / "bin" / name
            fake.write_text(FAKE_CLAUDE, encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.log = self.root / "log"
        patcher = mock.patch.dict(os.environ, {
            "PATH": str(self.root / "bin") + os.pathsep + "/usr/bin:/bin", "AGENTLEDGER_HOME": str(self.root),
            "HOME": str(self.root), "FAKE_CLAUDE_LOG": str(self.log), "FAKE_CLAUDE_ANSWER": '{"num_turns": 0}'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def error(self):
        return plan.last_refreshes(self.conn)[0]["error"]

    def refresh(self, minutes=30, after=0.0, antigravity=0, **env):
        with mock.patch.dict(os.environ, env), mock.patch.object(plan.time, "time", return_value=NOW + after):
            plan.refresh(self.conn, config.Config(local_name="laptop", claude_plan_minutes=minutes,
                                                   antigravity_plan_minutes=antigravity))
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def test_off_by_default(self):
        self.assertEqual(self.refresh(minutes=0), 0)

    def test_asks_once_per_interval(self):
        self.assertEqual([self.refresh(after=60 * minute) for minute in (0, 10, 20, 30, 40)], [1, 1, 1, 2, 2])
        self.assertIsNone(self.error())
        self.assertTrue(self.log.read_text().startswith(str(self.root) + "|-p /usage "))

    def test_failures_are_noted_and_do_not_raise(self):
        for env, words in (({"FAKE_CLAUDE_ANSWER": "not json", "FAKE_CLAUDE_EXIT": "3"}, "no usable answer (exit 3)"),
                           ({"FAKE_CLAUDE_ANSWER": '{"num_turns": 0, "is_error": true}'}, "reported an error"),
                           ({"PATH": "/usr/bin:/bin"}, "not installed")):
            with self.subTest(words=words):
                self.conn.execute("DELETE FROM meta WHERE key = 'claude_plan'")
                self.refresh(**env)
                self.assertIn(words, self.error())

    def agy(self, *groups, after=0.0, **answer):
        content = dict({"num_turns": 0, "status": "SUCCESS", "command": {"data": {"groups": groups}}}, **answer)
        self.refresh(minutes=0, antigravity=30, after=after, FAKE_CLAUDE_ANSWER=json.dumps(content))
        return plan.plan(self.conn, NOW + after)

    def test_antigravity_readings_come_from_the_answer(self):
        def bucket(window, left, ends=None):
            return {"window": window, "remaining_fraction": left, "reset_time": ends and fx_time(ends)}
        for model, cost in (("gemini-4-neon", 1.0), ("claude-opus-5-5", 2.0), ("gpt-6.2-sol", 4.0)):
            rows.call(self.conn, tool="antigravity", model=model, ts=NOW - 60, cost=cost)
        data = self.agy({"name": "Gemini Models", "buckets": [bucket("weekly", 0.72, ENDS),
                                                              bucket("5h", 0.98, NOW + 9000)]},
                        {"name": "Claude and GPT models", "buckets": [bucket("weekly", 0.5, ENDS), bucket("5h", 1),
                                                                      bucket("lunar", 0.1, ENDS)]})
        self.assertEqual([(row["name"], round(row["used"], 4), row["cost"]) for row in data["limits"]],
                         [("weekly, Claude and GPT", 0.5, 6.0), ("5 hours, Gemini", 0.02, 1.0),
                          ("weekly, Gemini", 0.28, 1.0)])
        self.assertTrue(self.log.read_text().endswith("|usage --output-format json\n"))
        later = self.agy(after=WEEK)
        self.assertEqual({row["name"] for row in later["past"]}, {"weekly, Claude and GPT", "weekly, Gemini"})

    def test_an_antigravity_answer_of_another_shape_is_a_failure(self):
        for answer, words in (({"command": {"data": {"groups": [{"name": "x"}]}}}, "no usable answer"),
                              ({"command": None}, "no usable answer"), ({"status": "ERROR"}, "reported an error")):
            with self.subTest(answer=answer):
                self.conn.execute("DELETE FROM meta WHERE key = 'antigravity_plan'")
                self.assertEqual(self.agy(**answer)["limits"], [])
                self.assertIn(words, self.error())

    def test_a_model_call_stops_the_requests_for_a_day(self):
        self.refresh(FAKE_CLAUDE_ANSWER='{"num_turns": 1}')
        self.assertEqual(self.error(), plan.MODEL_CALL)
        self.assertEqual([self.refresh(after=hours * 3600) for hours in (1, 12, 24)], [1, 1, 2])

    def test_sync_asks_for_the_local_machine_only_and_not_for_another_home(self):
        cfg = config.Config(local_name="laptop", claude_plan_minutes=30)
        with mock.patch.object(plan, "_ask", return_value=([], None)) as ask:
            sync.sync(self.conn, cfg, home=str(self.root))
            ask.assert_not_called()
            sync.sync(self.conn, cfg)
            ask.assert_called_once()


if __name__ == "__main__":
    unittest.main()
