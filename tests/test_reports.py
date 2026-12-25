import _path  # noqa: F401
import json
import os
import time
import unittest

import _rows as rows
from _rows import DAY, MIDNIGHT, NOW
from agentledger import derive, reports, store

START, END = NOW - DAY, NOW


class ReportCase(unittest.TestCase):
    def setUp(self):
        old = os.environ.get("TZ")
        self.addCleanup(self._set_tz, old)
        self._set_tz("UTC")
        self.conn = rows.new_store()
        self.addCleanup(self.conn.close)

    @staticmethod
    def _set_tz(value):
        if value is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = value
        time.tzset()

    def summary(self, **options):
        return reports.summary(self.conn, START, END, **options)

    def turns(self, **options):
        return reports.turns(self.conn, START, END, **options)

    def only_turn(self, prompt_id):
        return next(row for row in self.turns()["rows"] if row["id"] == prompt_id)

    def only_run(self):
        runs = reports.agents(self.conn, START, END)["runs"]
        self.assertEqual(len(runs), 1)
        return runs[0]


def by(items, key, name="key"):
    return next(item for item in items if item[name] == key)


class PeriodTest(ReportCase):
    def test_days_are_calendar_days_with_today_included(self):
        self.assertEqual(reports.period(1, NOW), (MIDNIGHT, NOW))
        self.assertEqual(reports.period(7, NOW), (MIDNIGHT - 6 * DAY, NOW))
        with self.assertRaises(ValueError):
            reports.period(0, NOW)

    def test_period_uses_local_midnight(self):
        self._set_tz("Etc/GMT+9")  # nine hours behind UTC: NOW is 23:00 on the day before
        self.assertEqual(reports.period(1, NOW)[0], NOW - 23 * 3600)

    def test_range_includes_start_and_excludes_end(self):
        rows.call(self.conn, ts=START, cost=1.0)
        rows.call(self.conn, ts=END, cost=2.0)
        rows.call(self.conn, ts=START - 0.5, cost=4.0)
        self.assertEqual(self.summary()["totals"]["cost"], 1.0)

    def test_day_buckets_split_at_midnight(self):
        rows.call(self.conn, ts=MIDNIGHT - 1, cost=1.0)
        rows.call(self.conn, ts=MIDNIGHT, cost=2.0)
        days = {row["key"]: row["cost"] for row in self.summary()["by_day"]}
        self.assertEqual(days, {"2027-01-14": 1.0, "2027-01-15": 2.0})

    def test_days_come_in_date_order(self):
        for back, cost in ((0, 2.0), (1, 9.0), (2, 1.0)):
            rows.call(self.conn, ts=NOW - 60 - back * DAY, cost=cost)
        rows.prompt(self.conn, ts=NOW - 60 - 3 * DAY)
        result = reports.summary(self.conn, NOW - 5 * DAY, NOW)
        self.assertEqual([row["key"] for row in result["by_day"]],
                         ["2027-01-12", "2027-01-13", "2027-01-14", "2027-01-15"])


class SummaryTest(ReportCase):
    def test_role_follows_thread_kind_and_defaults_to_main(self):
        rows.thread(self.conn, "main-1")
        for number, kind in enumerate(("agent", "workflow_agent", "guardian")):
            rows.agent(self.conn, "agent-%d" % number, kind=kind)
            rows.call(self.conn, thread="agent-%d" % number, cost=1.0)
        rows.call(self.conn, thread="main-1", cost=10.0)
        rows.call(self.conn, thread="not-in-threads", cost=20.0)
        costs = {row["key"]: row["cost"] for row in self.summary()["by_role"]}
        self.assertEqual(costs, {"main": 30.0, "sub": 3.0})

    def test_filters_by_machine_and_tool(self):
        rows.call(self.conn, cost=1.0)
        rows.call(self.conn, cost=2.0, machine="buildbox")
        rows.call(self.conn, cost=4.0, tool="codex")
        rows.prompt(self.conn, machine="buildbox")
        self.assertEqual(self.summary(machine="buildbox")["totals"]["cost"], 2.0)
        self.assertEqual(self.summary(machine="buildbox")["totals"]["turns"], 1)
        self.assertEqual(self.summary(tool="codex")["totals"]["cost"], 4.0)
        self.assertEqual(self.summary(tool="codex")["totals"]["turns"], 0)
        self.assertEqual(self.summary(machine="buildbox", tool="codex")["totals"]["calls"], 0)

    def test_unpriced_calls_stay_out_of_sums_and_are_counted(self):
        rows.call(self.conn, cost=1.5)
        rows.call(self.conn, cost=None, model="mystery-1", in_tok=500)
        result = self.summary()
        self.assertEqual((result["totals"]["cost"], result["totals"]["calls"]), (1.5, 2))
        self.assertEqual(result["totals"]["unpriced_calls"], 1)
        self.assertEqual(result["totals"]["in_tok"], 600)
        self.assertEqual(by(result["by_model"], "mystery-1")["cost"], 0.0)
        self.assertEqual(result["unpriced"], [{"model": "mystery-1", "calls": 1}])

    def test_a_share_of_the_cost_is_unknown_when_no_call_has_a_price(self):
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, cost=None, model="mystery-1", effort="low")
        rows.call(self.conn, cost=2.0, thread="agent-1", in_tok=250_000)
        summary = self.summary()
        self.assertEqual([(row["key"], row["share"]) for row in summary["by_model"]],
                         [("claude-opus-5-6", 1.0), ("mystery-1", None)])
        self.assertEqual([row["share"] for row in reports.models(self.conn, START, END)["rows"]], [1.0, None])
        features = reports.features(self.conn, START, END)
        self.assertEqual([(row["share"], row["unpriced_calls"]) for row in features["effort"]], [(1.0, 0), (None, 1)])
        self.assertIsNone(features["sub_share"], "the main calls have no price, so the agents are not 100 percent")
        buckets = reports.efficiency(self.conn, START, END)["context"]["buckets"]
        self.assertEqual([(row["share"], row["unpriced_calls"]) for row in buckets],
                         [(None, 1), (0.0, 0), (0.0, 0), (1.0, 0), (0.0, 0)])

    def test_breakdowns_and_cube_add_up_to_the_totals(self):
        rows.call(self.conn, cost=1.0, effort="low")
        rows.call(self.conn, cost=3.0, model="claude-haiku-5-5", machine="buildbox", ts=MIDNIGHT - 5)
        result = self.summary()
        for name in ("by_day", "by_machine", "by_tool", "by_model", "by_role", "by_effort", "cube"):
            self.assertEqual(sum(row["cost"] for row in result[name]), 4.0, name)
        self.assertEqual([(row["key"], row["share"]) for row in result["by_machine"]],
                         [("buildbox", 0.75), ("laptop", 0.25)])

    def test_turns_count_human_prompts_and_per_model_the_turns_that_used_it(self):
        first, second = rows.prompt(self.conn), rows.prompt(self.conn)
        rows.prompt(self.conn, origin="notification", root_prompt=first)
        rows.call(self.conn, root_prompt=first)
        rows.call(self.conn, root_prompt=first)
        rows.call(self.conn, root_prompt=first, model="claude-haiku-5-5")
        rows.call(self.conn, root_prompt=second)
        result = self.summary()
        self.assertEqual(result["totals"]["turns"], 2)
        self.assertEqual({row["key"]: row["turns"] for row in result["by_model"]},
                         {"claude-opus-5-6": 2, "claude-haiku-5-5": 1})


class OverviewTest(ReportCase):
    def test_periods_and_today(self):
        rows.machine(self.conn)
        rows.agent(self.conn, "agent-1")
        for days_back, cost in ((0, 1.0), (1, 2.0), (6, 4.0), (7, 8.0), (29, 16.0), (30, 32.0)):
            rows.call(self.conn, ts=NOW - 60 - days_back * DAY, cost=cost)
        rows.call(self.conn, thread="agent-1", cost=3.0, in_tok=0, cr_tok=900, machine="buildbox")
        result = reports.overview(self.conn, now=NOW)
        costs = {name: totals["cost"] for name, totals in result["periods"].items()}
        self.assertEqual(costs, {"today": 4.0, "yesterday": 2.0, "last_7_days": 10.0, "last_30_days": 34.0})
        self.assertEqual(result["periods"]["today"]["sub_share"], 0.75)
        self.assertEqual(result["periods"]["today"]["cache_hit"], 0.9)
        self.assertEqual([row["key"] for row in result["today"]["by_machine"]], ["buildbox", "laptop"])
        self.assertEqual(result["machines"][0]["age_s"], 60)


class ModelMatchTest(unittest.TestCase):
    def test_requested_name_is_the_id_or_a_whole_part_of_it(self):
        for requested in ("opus", "claude-opus-5-6", "OPUS", "opus[1m]", "opus-5"):
            self.assertTrue(reports.model_matches(requested, "claude-opus-5-6"), requested)
        for requested in ("sonnet", "opu", "claude-opus-5-5", ""):
            self.assertFalse(reports.model_matches(requested, "claude-opus-5-6"), requested)

    def test_context_suffix_and_case_are_ignored_on_both_sides(self):
        for requested in ("claude-opus-5-6", "opus[1m]", "Claude-Opus-5-6[1M]"):
            self.assertTrue(reports.model_matches(requested, "claude-opus-5-6[1m]"), requested)
        self.assertTrue(reports.model_matches("gpt-6.2-sol", "GPT-6.2-sol"))
        self.assertFalse(reports.model_matches("opus", None))


class ModelsTest(ReportCase):
    def test_row_figures(self):
        rows.call(self.conn, thread="a", in_tok=100, cr_tok=300, out_tok=40, think_tok=10, req_model="opus")
        rows.call(self.conn, thread="b", in_tok=0, cr_tok=600, out_tok=60, think_tok=15, req_model="sonnet")
        row = reports.models(self.conn, START, END)["rows"][0]
        self.assertEqual((row["ctx_avg"], row["out_avg"], row["cache_hit"], row["think_share"]),
                         (500, 50, 0.9, 0.25))
        self.assertEqual((row["threads"], row["req_other"], row["share"]), (2, 1, 1.0))

    def test_leads_describe_the_turns_of_a_lead_model(self):
        rows.agent(self.conn, "agent-1")
        good = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=good, cost=1.0)
        bad = rows.prompt(self.conn, ts=NOW - 1800)
        rows.call(self.conn, root_prompt=bad, ts=NOW - 1700, cost=2.0)
        rows.call(self.conn, root_prompt=bad, ts=NOW - 1600, cost=5.0, thread="agent-1", model="claude-haiku-5-5")
        for kind in ("interrupt", "tool_error", "api_error", "denial", "compaction", "pr_link"):
            rows.event(self.conn, kind, root_prompt=bad, s="x")
        lead, = reports.models(self.conn, START, END)["leads"]
        self.assertEqual((lead["model"], lead["effort"], lead["turns"], lead["cost"]),
                         ("claude-opus-5-6", "high", 2, 8.0))
        self.assertEqual((lead["cost_median"], lead["sub_share"], lead["agents_avg"]), (4.0, 0.625, 0.5))
        self.assertAlmostEqual(lead["cost_p90"], 6.4)
        for name in ("interrupted_pct", "tool_error_pct", "api_error_pct", "denial_pct"):
            self.assertEqual(lead[name], 0.5, name)
        self.assertEqual((lead["pr_turns"], lead["compaction_turns"], lead["maybe_corrected_pct"]), (1, 1, 0))


class TurnTest(ReportCase):
    def test_turn_holds_late_agent_calls_and_calls_after_the_range(self):
        rows.thread(self.conn, "main-1", title="Parser", cwd="/home/alex/proj")
        rows.agent(self.conn, "agent-1")
        first = rows.prompt(self.conn, ts=NOW - 1000, flags="ultra_effort,workflow_keyword", command="/plan")
        second = rows.prompt(self.conn, ts=NOW - 500)
        rows.call(self.conn, ts=NOW - 990, root_prompt=first, cost=1.0)
        rows.call(self.conn, ts=NOW - 490, root_prompt=second, cost=2.0)
        rows.call(self.conn, ts=NOW - 400, root_prompt=first, cost=4.0, thread="agent-1")
        rows.call(self.conn, ts=NOW + 400, root_prompt=first, cost=8.0, thread="agent-1")
        row = self.only_turn(first)
        self.assertEqual((row["cost"], row["main_cost"], row["sub_cost"]), (13.0, 1.0, 12.0))
        self.assertEqual((row["calls"], row["agents"]), (3, 1))
        self.assertEqual((row["session"], row["title"], row["project"]), ("main-1", "Parser", "proj"))
        self.assertEqual((row["flags"], row["command"]), (["ultra_effort", "workflow_keyword"], "/plan"))
        self.assertEqual(self.only_turn(second)["cost"], 2.0)

    def test_turn_belongs_to_the_range_of_its_prompt(self):
        early = rows.prompt(self.conn, ts=START - 10)
        rows.call(self.conn, ts=START + 10, root_prompt=early)
        self.assertEqual(self.turns()["rows"], [])

    def test_same_prompt_id_in_another_tool_is_another_turn(self):
        rows.prompt(self.conn, id="p1")
        rows.call(self.conn, root_prompt="p1", tool="codex", cost=5.0)
        self.assertEqual(self.only_turn("p1")["cost"], 0)

    def test_calls_without_a_prompt_are_one_line_in_the_stats(self):
        prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=prompt, cost=1.0)
        rows.call(self.conn, cost=7.0)
        stats = self.turns()["stats"]
        self.assertEqual((stats["turns"], stats["cost"]), (1, 1.0))
        self.assertEqual((stats["no_prompt_calls"], stats["no_prompt_cost"]), (1, 7.0))

    def test_lead_model_has_the_most_output_of_the_main_calls(self):
        rows.agent(self.conn, "agent-1")
        prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=prompt, model="claude-haiku-5-5", effort="low", out_tok=60, cost=9.0)
        rows.call(self.conn, root_prompt=prompt, out_tok=50)
        rows.call(self.conn, root_prompt=prompt, out_tok=50)
        for _ in range(3):
            rows.call(self.conn, root_prompt=prompt, model="gpt-x", out_tok=5)
        rows.call(self.conn, root_prompt=prompt, model="claude-sonnet-5-6", out_tok=900, thread="agent-1")
        row = self.only_turn(prompt)
        self.assertEqual((row["lead_model"], row["lead_effort"]), ("claude-opus-5-6", "high"))

    def test_duration_is_the_largest_turn_end(self):
        prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 3000)
        rows.event(self.conn, "turn_end", root_prompt=prompt, n=5000)
        rows.event(self.conn, "turn_end", root_prompt=prompt, n=42000)
        self.assertEqual(self.only_turn(prompt)["duration_s"], 42)

    def test_duration_falls_back_to_the_last_call_of_the_prompts_own_thread(self):
        rows.agent(self.conn, "agent-1")
        prompt = rows.prompt(self.conn, ts=NOW - 3600)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 3500)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 100, thread="agent-1")
        self.assertEqual(self.only_turn(prompt)["duration_s"], 100)
        self.assertIsNone(self.only_turn(rows.prompt(self.conn))["duration_s"])

    def test_outcome_events_are_counted(self):
        prompt = rows.prompt(self.conn)
        for kind in ("interrupt", "tool_error", "tool_error", "api_error", "denial", "compaction"):
            rows.event(self.conn, kind, root_prompt=prompt)
        rows.event(self.conn, "pr_link", root_prompt=prompt, s="https://example.com/pr/1")
        row = self.only_turn(prompt)
        self.assertIs(row["interrupted"], True)
        self.assertEqual((row["tool_errors"], row["api_errors"], row["denials"], row["compactions"]), (2, 1, 1, 1))
        self.assertEqual(row["pr"], "https://example.com/pr/1")

    def test_duration_of_an_aborted_turn_is_the_recorded_one(self):
        rows.agent(self.conn, "agent-1")
        prompt = rows.prompt(self.conn, ts=NOW - 3600)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 3595)
        rows.event(self.conn, "interrupt", root_prompt=prompt, n=None)  # Claude Code records no duration
        self.assertEqual(self.only_turn(prompt)["duration_s"], 5)
        rows.event(self.conn, "interrupt", root_prompt=prompt, n=7000)
        self.assertEqual(self.only_turn(prompt)["duration_s"], 7)
        # The end of an agent says nothing about the turn that started it.
        rows.event(self.conn, "turn_end", root_prompt=prompt, n=90000, thread="agent-1")
        rows.event(self.conn, "interrupt", root_prompt=prompt, n=80000, thread="agent-1")
        self.assertEqual(self.only_turn(prompt)["duration_s"], 7)
        rows.event(self.conn, "turn_end", root_prompt=prompt, n=6000)
        self.assertEqual(self.only_turn(prompt)["duration_s"], 6)

    def test_turns_with_unpriced_calls_stay_out_of_the_median_and_count_in_the_sum(self):
        for costs in ((None,), (None, 1.0), (6.0,)):
            prompt = rows.prompt(self.conn)
            for cost in costs:
                rows.call(self.conn, root_prompt=prompt, cost=cost)
        stats = self.turns()["stats"]
        self.assertEqual((stats["turns"], stats["unpriced_turns"], stats["cost"]), (3, 2, 7.0))
        self.assertEqual((stats["cost_median"], stats["cost_p90"]), (6.0, 6.0))
        lead, = reports.models(self.conn, START, END)["leads"]
        self.assertEqual((lead["turns"], lead["unpriced_turns"], lead["cost"]), (3, 2, 7.0))
        self.assertEqual((lead["cost_median"], lead["cost_p90"]), (6.0, 6.0))

    def test_without_a_fully_priced_turn_there_is_no_median(self):
        rows.call(self.conn, root_prompt=rows.prompt(self.conn), cost=None)
        stats = self.turns()["stats"]
        self.assertEqual((stats["cost"], stats["cost_median"], stats["cost_p90"]), (0.0, None, None))
        lead, = reports.models(self.conn, START, END)["leads"]
        self.assertEqual((lead["cost_median"], lead["cost_p90"], lead["sub_share"]), (None, None, None))

    def test_limit_and_sort(self):
        for minutes, cost in ((30, 1.0), (20, 3.0), (10, 2.0)):
            prompt = rows.prompt(self.conn, ts=NOW - minutes * 60)
            rows.call(self.conn, root_prompt=prompt, cost=cost)
        self.assertEqual([row["cost"] for row in self.turns(limit=2)["rows"]], [3.0, 2.0])
        self.assertEqual([row["cost"] for row in self.turns(sort="time")["rows"]], [1.0, 3.0, 2.0])
        self.assertEqual(self.turns(limit=2)["stats"]["turns"], 3)
        with self.assertRaises(ValueError):
            self.turns(sort="size")


class MaybeCorrectedTest(ReportCase):
    def corrected(self, text, gap=60, **values):
        prompt = rows.prompt(self.conn, ts=NOW - 7200)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 7000)
        rows.prompt(self.conn, text=text, ts=NOW - 7000 + gap, **values)
        return self.only_turn(prompt)["maybe_corrected"]

    def test_correction_soon_after(self):
        self.assertTrue(self.corrected("No, that is not it"))

    def test_window_runs_from_the_last_call_to_thirty_minutes(self):
        self.assertTrue(self.corrected("undo that", gap=1800))

    def test_a_late_call_does_not_move_the_window(self):
        rows.agent(self.conn, "agent-1")
        for thread in ("agent-1", "main-1"):
            with self.subTest(thread):
                prompt = rows.prompt(self.conn, ts=NOW - 9000)
                rows.call(self.conn, root_prompt=prompt, ts=NOW - 8990)
                rows.prompt(self.conn, text="undo that", ts=NOW - 1000)
                rows.call(self.conn, root_prompt=prompt, ts=NOW - 900, thread=thread)
                self.assertFalse(self.only_turn(prompt)["maybe_corrected"])
                self.conn.execute("DELETE FROM prompts")

    def test_an_agent_call_does_not_start_the_window(self):
        rows.agent(self.conn, "agent-1")
        prompt = rows.prompt(self.conn, ts=NOW - 9000)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 8990)
        rows.call(self.conn, root_prompt=prompt, ts=NOW - 1100, thread="agent-1")
        rows.prompt(self.conn, text="undo that", ts=NOW - 1000)
        self.assertFalse(self.only_turn(prompt)["maybe_corrected"])

    def test_the_gap_runs_from_zero(self):
        self.assertTrue(self.corrected("undo that", gap=0))

    def test_a_prompt_before_any_answer_corrects_nothing(self):
        self.assertFalse(self.corrected("undo that", gap=-1))

    def test_too_late(self):
        self.assertFalse(self.corrected("undo that", gap=1801))

    def test_other_text(self):
        self.assertFalse(self.corrected("now add the docs"))

    def test_no_text(self):
        self.assertFalse(self.corrected(None))

    def test_other_thread(self):
        self.assertFalse(self.corrected("wrong", thread="main-2"))

    def test_not_a_human_prompt(self):
        self.assertFalse(self.corrected("wrong", origin="notification"))

    def test_phrases_match_whole_words_and_curly_quotes(self):
        self.assertTrue(reports.is_correction("That\u2019s wrong"))
        self.assertFalse(reports.is_correction("nothing else"))


class SessionTest(ReportCase):
    def setUp(self):
        super().setUp()
        rows.thread(self.conn, "main-1", title="Parser", cwd="/home/alex/proj", entry="cli")
        rows.agent(self.conn, "agent-1")
        rows.agent(self.conn, "agent-2", parent="agent-1")

    def test_session_is_the_root_thread(self):
        prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=prompt, cost=1.0, in_tok=100, cr_tok=0)
        rows.call(self.conn, root_prompt=prompt, cost=2.0, thread="agent-1", in_tok=0, cr_tok=300)
        rows.call(self.conn, root_prompt=prompt, cost=4.0, thread="agent-2", in_tok=0, cr_tok=400)
        rows.call(self.conn, cost=3.0, thread="unknown-1")
        rows.event(self.conn, "compaction", thread="agent-1")
        first, second = reports.sessions(self.conn, START, END)["rows"]
        self.assertEqual((first["id"], first["title"], first["project"], first["entry"]),
                         ("main-1", "Parser", "proj", "cli"))
        self.assertEqual((first["cost"], first["main_cost"], first["sub_cost"]), (7.0, 1.0, 6.0))
        self.assertEqual((first["agents"], first["turns"], first["compactions"], first["ctx_max"]), (2, 1, 1, 400))
        self.assertEqual(first["cache_hit"], 0.875)
        self.assertEqual((second["id"], second["title"], second["machine"]), ("unknown-1", None, "laptop"))

    def test_models_are_the_three_most_expensive(self):
        for number in range(4):
            rows.call(self.conn, model="model-%d" % number, cost=float(number))
        row, = reports.sessions(self.conn, START, END)["rows"]
        self.assertEqual(row["models"], ["model-3", "model-2", "model-1"])

    def test_one_session_covers_all_its_turns_and_agents(self):
        late = rows.prompt(self.conn, ts=NOW - 10)
        early = rows.prompt(self.conn, ts=NOW - 90 * DAY)
        rows.call(self.conn, root_prompt=early, ts=NOW - 90 * DAY, cost=1.0)
        rows.call(self.conn, root_prompt=late, ts=NOW - 5, cost=2.0, thread="agent-1")
        rows.call(self.conn, cost=50.0, thread="main-2")
        result = reports.session(self.conn, "main-1")
        self.assertEqual(result["session"]["cost"], 3.0)
        self.assertEqual([row["id"] for row in result["turns"]], [early, late])
        self.assertEqual([row["id"] for row in result["agents"]], ["agent-1"])

    def test_rows_without_a_time_come_last(self):
        timed = rows.prompt(self.conn, ts=NOW - 100)
        untimed = [rows.prompt(self.conn, id=id, ts=None) for id in ("a", "b")]
        rows.agent(self.conn, "agent-0")
        for thread, ts in (("agent-0", None), ("agent-1", None), ("agent-2", NOW - 50)):
            rows.call(self.conn, thread=thread, ts=ts, root_prompt=timed)
        result = reports.session(self.conn, "main-1")
        self.assertEqual([row["id"] for row in result["turns"]], [timed] + untimed)
        self.assertEqual([row["id"] for row in result["agents"]], ["agent-2", "agent-0", "agent-1"])
        self.assertEqual([row["start_ts"] for row in result["agents"]], [NOW - 50, None, None])

    def test_prefix_must_be_unique(self):
        rows.call(self.conn)
        self.assertEqual(reports.session(self.conn, "mai")["session"]["id"], "main-1")
        rows.thread(self.conn, "main-12")
        self.assertEqual(reports.session(self.conn, "main-1")["session"]["id"], "main-1")
        for unknown in ("main", "nope", ""):
            with self.assertRaises(LookupError):
                reports.session(self.conn, unknown)


class AgentRunTest(ReportCase):
    def test_run_figures(self):
        rows.spawn(self.conn, id="toolu_1", req_model="opus", req_effort="high", background=1, status="completed")
        rows.agent(self.conn, "agent-1", spawn="toolu_1", root_prompt="p1")
        rows.call(self.conn, thread="agent-1", ts=NOW - 100, in_tok=10, cr_tok=20, cw_tok=30, cw1h_tok=40)
        rows.call(self.conn, thread="agent-1", ts=NOW - 60, in_tok=9000)
        rows.call(self.conn, thread="agent-1", ts=NOW - 40, model="claude-haiku-5-5", out_tok=5000)
        run = self.only_run()
        self.assertEqual((run["model"], run["effort"], run["calls"], run["cost"]), ("claude-opus-5-6", "high", 3, 3.0))
        self.assertEqual((run["first_ctx"], run["duration_s"], run["turn"]), (100, 60, "p1"))
        self.assertEqual((run["req_model"], run["background"], run["failed"]), ("opus", True, False))
        self.assertEqual(reports.agents(self.conn, START, END)["mismatch"], [])

    def test_first_request_is_the_first_of_the_thread_not_of_the_range(self):
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, thread="agent-1", ts=START - 10, in_tok=777)
        rows.call(self.conn, thread="agent-1", ts=START + 10, in_tok=5)
        self.assertEqual(self.only_run()["first_ctx"], 777)

    def test_a_call_or_a_spawn_without_a_time_is_not_the_first(self):
        rows.agent(self.conn, "agent-1", agent_type=None)
        rows.spawn(self.conn, child="agent-1", agent_type="unknown", ts=None)
        rows.spawn(self.conn, child="agent-1", agent_type="reviewer")
        rows.call(self.conn, thread="agent-1", ts=None, in_tok=5)
        rows.call(self.conn, thread="agent-1", in_tok=777)
        run = self.only_run()
        self.assertEqual((run["first_ctx"], run["agent_type"]), (777, "reviewer"))

    def test_spawn_is_found_by_child_when_the_thread_does_not_name_it(self):
        rows.agent(self.conn, "agent-1", spawn=None, agent_type=None)
        rows.spawn(self.conn, child="agent-1", agent_type="reviewer", status="error")
        rows.call(self.conn, thread="agent-1")
        run = self.only_run()
        self.assertEqual((run["agent_type"], run["failed"]), ("reviewer", True))

    def test_types_and_mismatch(self):
        for number, (req_model, req_effort) in enumerate((("sonnet", None), (None, "low"), ("opus", "high"))):
            agent = rows.agent(self.conn, "agent-%d" % number, spawn="toolu_%d" % number)
            rows.spawn(self.conn, id="toolu_%d" % number, req_model=req_model, req_effort=req_effort)
            rows.call(self.conn, thread=agent, cost=1.0 + number, in_tok=100 * (number + 1))
        rows.call(self.conn, thread="main-1", cost=100.0)
        result = reports.agents(self.conn, START, END)
        kind, = result["types"]
        self.assertEqual((kind["agent_type"], kind["runs"], kind["cost"], kind["cost_avg"]), ("searcher", 3, 6.0, 2.0))
        self.assertEqual((kind["first_ctx_avg"], kind["first_ctx_p90"]), (200, 280))
        self.assertEqual([(row["req_model"], row["req_effort"], row["runs"]) for row in result["mismatch"]],
                         [(None, "low", 1), ("sonnet", None, 1)])

    def asked(self, req_model=None, req_effort=None, **values):
        """What ``mismatch`` lists for one run on claude-opus-5-6 with high effort."""
        tool = values.get("tool", "claude")
        rows.agent(self.conn, "agent-1", tool=tool, spawn="toolu_1")
        rows.spawn(self.conn, id="toolu_1", tool=tool, req_model=req_model, req_effort=req_effort)
        rows.call(self.conn, thread="agent-1", **values)
        result = reports.agents(self.conn, START, END)
        self.assertEqual((result["runs"][0]["req_model"], result["runs"][0]["req_effort"]), (req_model, req_effort))
        return [(row["req_model"], row["req_effort"]) for row in result["mismatch"]]

    def test_inherit_asks_for_nothing(self):
        self.assertEqual(self.asked("inherit", " Inherit"), [])

    def test_case_and_spaces_of_a_requested_effort_do_not_count(self):
        self.assertEqual(self.asked("Opus", "High "), [])

    def test_an_alias_of_antigravity_cannot_be_judged(self):
        self.assertEqual(self.asked("pro", tool="antigravity", model="gemini-4-neon"), [])

    def test_the_same_alias_of_another_tool_is_judged(self):
        self.assertEqual(self.asked("pro", "low"), [("pro", "low")])

    def mixed_run(self):
        """One run: two cheap calls, one expensive call, one without a price."""
        rows.agent(self.conn, "agent-1", spawn="toolu_1")
        rows.spawn(self.conn, id="toolu_1", req_model="cheap")
        for model, cost in (("cheap", 0.25), ("cheap", 0.25), ("expensive", 8.0), ("new-model", None)):
            rows.call(self.conn, thread="agent-1", model=model, cost=cost)

    def test_a_mixed_run_is_marked_and_led_by_the_model_that_cost_most(self):
        self.mixed_run()
        run = self.only_run()
        self.assertEqual((run["model"], run["cost"], run["calls"], run["mixed"]), ("expensive", 8.5, 4, True))
        self.assertEqual(run["models"], [
            {"model": "expensive", "effort": "high", "calls": 1, "cost": 8.0, "unpriced": 0},
            {"model": "cheap", "effort": "high", "calls": 2, "cost": 0.5, "unpriced": 0},
            {"model": "new-model", "effort": "high", "calls": 1, "cost": 0.0, "unpriced": 1}])
        result = reports.agents(self.conn, START, END)
        self.assertEqual([(row["model"], row["runs"], row["mixed"], row["cost"]) for row in result["mismatch"]],
                         [("expensive", 1, 1, 8.5)])
        self.assertEqual(result["unpriced"], [{"model": "new-model", "calls": 1}])

    def test_types_count_each_call_for_its_own_model_and_each_run_once(self):
        self.mixed_run()
        rows.agent(self.conn, "agent-2")
        rows.call(self.conn, thread="agent-2", model="cheap", cost=0.25)
        types = reports.agents(self.conn, START, END)["types"]
        self.assertEqual([(row["model"], row["runs"], row["used_in"], row["mixed"], row["calls"], row["cost"],
                           row["unpriced_calls"]) for row in types],
                         [("expensive", 1, 1, 1, 1, 8.0, 0), ("cheap", 1, 2, 0, 3, 0.75, 0),
                          ("new-model", 0, 1, 0, 1, 0.0, 1)])
        # The average is of whole runs, and the cost of the mixed run is not known in full.
        self.assertEqual([(row["cost_avg"], row["unpriced_runs"]) for row in types], [(None, 1), (0.25, 0), (None, 0)])

    def test_lead_without_a_price_has_the_most_tokens_then_the_most_calls(self):
        rows.agent(self.conn, "agent-1")
        for model, tokens in (("small", 10), ("small", 10), ("large", 500), ("other", 20)):
            rows.call(self.conn, thread="agent-1", model=model, in_tok=tokens, out_tok=0, cost=None)
        self.assertEqual(self.only_run()["model"], "large")
        self.conn.execute("DELETE FROM calls WHERE model = 'large'")
        self.assertEqual(self.only_run()["model"], "small")

    def test_lead_goes_by_tokens_when_most_of_them_have_no_price(self):
        rows.agent(self.conn, "agent-1")
        for _ in range(3):
            rows.call(self.conn, thread="agent-1", model="new-model", in_tok=500, out_tok=0, cost=None)
        rows.call(self.conn, thread="agent-1", model="helper", in_tok=1499, out_tok=0, cost=0.001)
        run = self.only_run()
        self.assertEqual((run["model"], run["mixed"]), ("new-model", True))
        self.assertEqual([part["model"] for part in run["models"]], ["new-model", "helper"])
        self.conn.execute("UPDATE calls SET out_tok = 1 WHERE model = 'helper'")  # as many with a price as without
        self.assertEqual(self.only_run()["model"], "helper")

    def test_another_effort_or_an_unnamed_model_does_not_make_a_run_mixed(self):
        rows.agent(self.conn, "agent-1")
        for values in ({}, {"effort": "low"}, {"model": None, "cost": None}):
            rows.call(self.conn, thread="agent-1", **values)
        run = self.only_run()
        self.assertEqual((run["mixed"], len(run["models"])), (False, 3))

    def test_workflow_cost_sums_the_threads_of_the_run(self):
        rows.thread(self.conn, "main-1")
        rows.run(self.conn, "wf_1", name="audit", status="completed", agents=2, duration_ms=9000)
        for number in (1, 2):
            rows.agent(self.conn, "agent-%d" % number, kind="workflow_agent", run="wf_1", root_prompt="p1")
            rows.call(self.conn, thread="agent-%d" % number, cost=2.0)
        rows.agent(self.conn, "agent-3", run="wf_2")
        rows.call(self.conn, thread="agent-3", cost=1.0)
        first, second = reports.agents(self.conn, START, END)["workflows"]
        self.assertEqual((first["name"], first["status"], first["agents"], first["cost"], first["duration_s"]),
                         ("audit", "completed", 2, 4.0, 9))
        self.assertEqual((first["session"], first["turn"]), ("main-1", "p1"))
        self.assertEqual((second["id"], second["name"], second["agents"]), ("wf_2", None, 1))


class FeaturesTest(ReportCase):
    def features(self):
        return reports.features(self.conn, START, END)

    def test_flags_and_commands(self):
        for cost, flags, command in ((6.0, "ultra_effort", "/plan"), (1.0, "", None), (1.0, "", None)):
            prompt = rows.prompt(self.conn, flags=flags, command=command)
            rows.call(self.conn, root_prompt=prompt, cost=cost)
        flag = by(self.features()["flags"], "ultra_effort")
        self.assertEqual((flag["turns"], flag["cost"], flag["share"], flag["cost_per_turn"]), (1, 6.0, 0.75, 6.0))
        self.assertEqual((flag["without"]["turns"], flag["without"]["cost_per_turn"]), (2, 1.0))
        self.assertEqual(self.features()["commands"], [{"key": "/plan", "turns": 1, "cost": 6.0, "unpriced_calls": 0}])

    def test_cost_per_turn_covers_fully_priced_turns(self):
        for flags, cost in (("ultra_effort", 6.0), ("ultra_effort", None), ("", None)):
            rows.call(self.conn, root_prompt=rows.prompt(self.conn, flags=flags), cost=cost)
        flag = by(self.features()["flags"], "ultra_effort")
        self.assertEqual((flag["turns"], flag["unpriced_turns"], flag["cost_per_turn"], flag["share"]),
                         (2, 1, 6.0, 1.0))
        without = flag["without"]
        self.assertEqual((without["turns"], without["unpriced_turns"], without["cost_per_turn"], without["share"]),
                         (1, 1, None, None))

    def test_skills_join_uses_and_attributed_calls(self):
        rows.event(self.conn, "skill", s="format")
        rows.event(self.conn, "skill", s="format", ts=START - 1)
        rows.call(self.conn, skill="format", cost=2.0)
        rows.call(self.conn, skill="lint", cost=1.0)
        self.assertEqual(self.features()["skills"], [
            {"key": "format", "uses": 1, "calls": 1, "cost": 2.0, "unpriced_calls": 0},
            {"key": "lint", "uses": 0, "calls": 1, "cost": 1.0, "unpriced_calls": 0}])

    def test_every_row_with_a_cost_says_how_many_calls_have_no_price(self):
        rows.thread(self.conn, "main-1", entry="cli")
        rows.agent(self.conn, "agent-1", run="wf_1")
        prompt = rows.prompt(self.conn, flags="ultra_effort", command="/plan")
        rows.event(self.conn, "skill", s="unused")
        rows.call(self.conn, root_prompt=prompt, cost=1.0)
        for _ in range(2):
            rows.call(self.conn, root_prompt=prompt, skill="lint", speed="fast", cost=None)
        rows.call(self.conn, root_prompt=prompt, thread="agent-1", cost=None)
        rows.call(self.conn, root_prompt=rows.prompt(self.conn), cost=None)
        result = self.features()
        flag = by(result["flags"], "ultra_effort")
        self.assertEqual((flag["unpriced_calls"], flag["without"]["unpriced_calls"]), (3, 1))
        self.assertEqual({row["key"]: row["unpriced_calls"] for row in result["skills"]}, {"lint": 2, "unused": 0})
        self.assertEqual([row["unpriced_calls"] for name in ("commands", "effort", "entries") for row in result[name]],
                         [3, 4, 4])
        self.assertEqual((result["fast"]["unpriced_calls"], result["workflows"]["unpriced_calls"]), (2, 1))

    def test_counts(self):
        rows.thread(self.conn, "main-1", entry="cli")
        rows.agent(self.conn, "agent-1", entry="other")
        rows.call(self.conn, speed="fast", cost=3.0)
        rows.call(self.conn, thread="agent-1", cost=1.0)
        rows.event(self.conn, "compaction", s="auto", n=100)
        rows.event(self.conn, "compaction", s="auto", n=300)
        rows.spawn(self.conn, background=1)
        rows.spawn(self.conn)
        result = self.features()
        self.assertEqual(result["fast"], {"calls": 1, "cost": 3.0, "unpriced_calls": 0})
        self.assertEqual(result["compactions"], [{"trigger": "auto", "count": 2, "n_avg": 200}])
        self.assertEqual(result["spawns"], [{"tool": "claude", "kind": "agent", "count": 2, "background": 1}])
        self.assertEqual(result["entries"], [{"tool": "claude", "entry": "cli", "sessions": 1, "calls": 2, "cost": 4.0,
                                              "unpriced_calls": 0}])
        self.assertEqual(result["sub_share"], 0.25)


class EfficiencyTest(ReportCase):
    def efficiency(self):
        return reports.efficiency(self.conn, START, END)

    def test_cache_hit_rate_is_reads_over_context(self):
        rows.call(self.conn, in_tok=10, cr_tok=60, cw_tok=20, cw1h_tok=10)
        rows.call(self.conn, in_tok=100, cr_tok=0, machine="buildbox")
        cache = self.efficiency()["cache"]
        self.assertEqual(cache["overall"], 0.3)
        self.assertEqual(by(cache["by_machine"], "laptop")["cache_hit"], 0.6)

    def test_cost_by_class_adds_up_with_long_context_and_fast_calls(self):
        rows.price(self.conn, "claude-")
        rows.price(self.conn, "claude-opus", input=1, fast_mult=2)
        rows.price(self.conn, "gpt-", long_over=1000, long_in_mult=2, long_out_mult=1.5, cache_write_1h=None)
        # claude-opus wins over claude-; fast doubles everything.
        fast = 2 * (1000 * 1 + 2000 * 0.2 + 300 * 5 + 400 * 8 + 500 * 20) / 1e6
        rows.call(self.conn, speed="fast", in_tok=1000, cr_tok=2000, cw_tok=300, cw1h_tok=400, out_tok=500, cost=fast)
        long = (2 * (1001 * 4 + 10 * 5) + 1.5 * 100 * 20) / 1e6
        rows.call(self.conn, tool="codex", model="gpt-x", in_tok=1001, cw1h_tok=10, out_tok=100, cost=long)
        at_limit = (1000 * 4 + 100 * 20) / 1e6
        rows.call(self.conn, tool="codex", model="gpt-x", in_tok=1000, out_tok=100, cost=at_limit)
        rows.call(self.conn, model="mystery-1", in_tok=10 ** 6, cost=None)
        classes = self.efficiency()["cost_by_class"]
        total = classes["total"]
        self.assertAlmostEqual(total["total"], fast + long + at_limit, places=12)
        self.assertAlmostEqual(total["input"] + total["cache_read"] + total["cache_write"] + total["output"],
                               fast + long + at_limit, places=12)
        self.assertAlmostEqual(by(classes["by_tool"], "claude")["cache_write"], 2 * (300 * 5 + 400 * 8) / 1e6)
        self.assertAlmostEqual(by(classes["by_tool"], "codex")["output"], (1.5 + 1) * 100 * 20 / 1e6)

    def rebuild(self, gap=60, before="claude-opus-5-6", compact_at=None, **values):
        """The rebuilds of a thread with one earlier call and one call of 30k uncached tokens after ``gap``."""
        ts = NOW - 1000
        rows.price(self.conn, "claude-")
        rows.call(self.conn, ts=ts - gap, model=before, in_tok=50_000)
        if compact_at is not None:
            rows.event(self.conn, "compaction", ts=ts + compact_at)
        rows.call(self.conn, **dict(dict(ts=ts, in_tok=0, cw_tok=20_000, cw1h_tok=10_000, cr_tok=1000), **values))
        return self.efficiency()["rebuilds"]

    def cause(self, **options):
        causes = [row["cause"] for row in self.rebuild(**options)["causes"] if row["events"]]
        self.assertLessEqual(len(causes), 1)
        return causes[0] if causes else None

    def test_rebuild_tokens_and_extra_cost(self):
        result = self.rebuild()
        self.assertEqual(by(result["causes"], "other", "cause")["tokens"], 30_000)
        self.assertAlmostEqual(result["largest"][0]["extra_cost"], (20_000 * 4.8 + 10_000 * 7.8) / 1e6)
        self.assertEqual(len(result["largest"]), 1)  # the first call of the thread is no rebuild

    def test_new_text_is_no_rebuild(self):
        rows.price(self.conn, "claude-")
        rows.call(self.conn, ts=NOW - 60, in_tok=15_000)
        rows.call(self.conn, ts=NOW - 30, in_tok=0, cr_tok=15_000, cw_tok=30_000)
        self.assertEqual(self.efficiency()["rebuilds"]["largest"], [])

    def test_only_the_lost_part_of_a_rebuild_costs_extra(self):
        rows.price(self.conn, "claude-")
        rows.call(self.conn, ts=NOW - 60, in_tok=25_000)
        rows.call(self.conn, ts=NOW - 30, in_tok=0, cw_tok=50_000)
        row = self.efficiency()["rebuilds"]["largest"][0]
        self.assertEqual(row["tokens"], 25_000)
        self.assertAlmostEqual(row["extra_cost"], 25_000 * 4.8 / 1e6)

    def test_a_rebuild_without_a_price_is_counted_and_not_in_the_extra_cost(self):
        self.rebuild()
        rows.call(self.conn, ts=NOW - 990, model="claude-opus-5-6", in_tok=30_000, cost=None)
        cause = by(self.efficiency()["rebuilds"]["causes"], "other", "cause")
        self.assertEqual((cause["events"], cause["tokens"], cause["unpriced"]), (2, 60_000, 1))
        self.assertAlmostEqual(cause["extra_cost"], (20_000 * 4.8 + 10_000 * 7.8) / 1e6)

    def test_a_tiered_model_has_no_rate_from_the_plain_price(self):
        rows.price(self.conn, "gemini-x")
        rows.call(self.conn, model="gemini-x", in_tok=1000, out_tok=0)
        rows.call(self.conn, model="gemini-x-tiered", in_tok=1000, out_tok=0)
        self.assertAlmostEqual(self.efficiency()["cost_by_class"]["total"]["input"], 1000 * 4 / 1e6)
        rows.price(self.conn, "gemini-x-tiered", input=6)
        self.assertAlmostEqual(self.efficiency()["cost_by_class"]["total"]["input"], 1000 * (4 + 6) / 1e6)

    def test_cause_compaction_comes_first(self):
        self.assertEqual(self.cause(compact_at=-10, gap=4000, before="claude-haiku-5-5"), "compaction")

    def test_compaction_before_the_previous_call_is_not_the_cause(self):
        self.assertEqual(self.cause(compact_at=-100), "other")

    def test_cause_model_change_comes_before_idle(self):
        self.assertEqual(self.cause(gap=4000, before="claude-haiku-5-5"), "model_change")

    def test_cause_idle(self):
        self.assertEqual(self.cause(gap=3601), "idle_over_1h")

    def test_cause_idle_of_exactly_one_hour(self):
        self.assertEqual(self.cause(gap=3600), "idle_over_5m")

    def test_cause_idle_five_minutes(self):
        self.assertEqual(self.cause(gap=301), "idle_over_5m")

    def test_cause_other(self):
        self.assertEqual(self.cause(gap=300), "other")

    def test_small_calls_are_no_rebuild(self):
        self.assertIsNone(self.cause(cw1h_tok=0, cw_tok=19_999))

    def test_mostly_cached_calls_are_no_rebuild(self):
        self.assertIsNone(self.cause(cr_tok=30_001))

    def test_previous_call_may_be_before_the_range(self):
        self.assertEqual(self.cause(gap=2 * DAY), "idle_over_1h")

    def test_context_buckets(self):
        for tokens in (31_999, 32_000, 150_000, 200_000, 400_000):
            rows.call(self.conn, in_tok=tokens - 1, cr_tok=1)
        context = self.efficiency()["context"]
        self.assertEqual([row["calls"] for row in context["buckets"]], [1] * 5)
        self.assertEqual(context["buckets"][0]["share"], 0.2)

    def test_first_request_covers_agent_runs_only(self):
        for number, tokens in enumerate((100, 200, 600)):
            rows.agent(self.conn, "agent-%d" % number)
            rows.call(self.conn, thread="agent-%d" % number, in_tok=tokens)
        rows.call(self.conn, thread="main-1", in_tok=10 ** 6)
        first = self.efficiency()["first_request"]
        self.assertEqual((first["runs"], first["median"], first["p90"]), (3, 200, 520))

    def test_first_request_of_main_sessions_per_machine_tool_and_entry(self):
        self.assertEqual(self.efficiency()["first_request_main"], [])
        rows.thread(self.conn, "main-1", entry="desktop")
        rows.thread(self.conn, "main-4", entry="headless")
        rows.call(self.conn, thread="main-4", in_tok=40)
        rows.call(self.conn, thread="main-1", ts=NOW - 100, in_tok=10, cr_tok=20, cw_tok=30, cw1h_tok=40)
        rows.call(self.conn, thread="main-1", ts=NOW - 50, in_tok=10 ** 6)
        rows.call(self.conn, thread="not-in-threads", in_tok=300)
        rows.call(self.conn, thread="main-2", tool="codex", in_tok=700)
        rows.call(self.conn, thread="main-3", machine="buildbox", in_tok=500)
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, thread="agent-1", in_tok=10 ** 6)
        self.assertEqual(self.efficiency()["first_request_main"], [
            {"machine": "buildbox", "tool": "claude", "entry": None, "sessions": 1, "median": 500, "p90": 500},
            {"machine": "laptop", "tool": "claude", "entry": None, "sessions": 1, "median": 300, "p90": 300},
            {"machine": "laptop", "tool": "claude", "entry": "desktop", "sessions": 1, "median": 100, "p90": 100},
            {"machine": "laptop", "tool": "claude", "entry": "headless", "sessions": 1, "median": 40, "p90": 40},
            {"machine": "laptop", "tool": "codex", "entry": None, "sessions": 1, "median": 700, "p90": 700},
        ])

    def test_a_main_session_that_began_before_the_range_has_no_first_request(self):
        rows.call(self.conn, ts=START - 60, in_tok=100)
        rows.call(self.conn, ts=START + 60, in_tok=10 ** 5)
        self.assertEqual(self.efficiency()["first_request_main"], [])

    def test_top_calls_are_the_most_expensive(self):
        for cost in range(25):
            rows.call(self.conn, cost=float(cost))
        self.assertEqual([row["cost"] for row in self.efficiency()["top_calls"]], [float(n) for n in range(24, 4, -1)])


class TasksTest(ReportCase):
    def tasks(self, **options):
        return reports.tasks(self.conn, START, END, **options)

    def session(self, id, cost=1.0, cwd="/home/alex/proj", branch="feature-x", ts=NOW - 3600, **values):
        rows.thread(self.conn, id, cwd=cwd, branch=branch, title="Title " + id, **values)
        return rows.call(self.conn, thread=id, cost=cost, ts=ts, **values)

    def test_sessions_of_one_branch_join_and_a_session_on_main_stays_apart(self):
        self.session("s1", 1.0)
        self.session("s2", 2.0, tool="codex")
        self.session("s3", 10.0, branch="main")
        self.session("s4", 0.5, branch="feature-y")
        self.session("s5", 0.25, machine="buildbox")
        result = self.tasks()
        self.assertEqual([(row["machine"], row["folder"], row["branch"], row["sessions"], row["cost"])
                          for row in result["rows"]],
                         [("laptop", "proj", None, 1, 10.0), ("laptop", "proj", "feature-x", 2, 3.0),
                          ("laptop", "proj", "feature-y", 1, 0.5), ("buildbox", "proj", "feature-x", 1, 0.25)])
        self.assertEqual(result["rows"][1]["tools"], ["claude", "codex"])
        self.assertEqual((result["tasks"], result["total"]["sessions"], result["total"]["cost"]), (4, 5, 13.75))

    def test_names_that_count_as_no_branch(self):
        for number, branch in enumerate(("main", "master", "HEAD", "", None)):
            self.session("s%d" % number, branch=branch)
        self.session("other", branch="main", cwd="/home/alex/other")
        self.assertEqual([(row["cwd"], row["branch"], row["sessions"]) for row in self.tasks()["rows"]],
                         [("/home/alex/proj", None, 5), ("/home/alex/other", None, 1)])

    def test_session_without_a_branch_joins_the_only_branch_that_its_folder_ever_had(self):
        self.session("old", cwd="/w/one", branch="feature-x", ts=START - 10 * rows.DAY)  # before the range
        self.session("s1", 1.0, cwd="/w/one", branch="HEAD")
        self.session("s2", 2.0, cwd="/w/one", branch=None, tool="codex")
        self.session("s3", 4.0, cwd="/w/none", branch="HEAD")
        self.session("s4", 8.0, cwd="/w/checkout", branch="feature-y")
        self.session("s5", 16.0, cwd="/w/checkout", branch="main")
        self.session("s6", 32.0, cwd="/w/checkout", branch="HEAD")
        self.session("s7", 64.0, cwd="/w/two", branch="a")
        self.session("s8", 128.0, cwd="/w/two", branch="b")
        self.session("s9", 256.0, cwd="/w/two", branch="")
        self.session("s10", 512.0, cwd="/w/one", branch="HEAD", machine="buildbox")
        self.assertEqual(
            [(row["machine"], row["cwd"], row["branch"], row["cost"]) for row in self.tasks()["rows"]],
            [("buildbox", "/w/one", None, 512.0), ("laptop", "/w/two", None, 256.0), ("laptop", "/w/two", "b", 128.0),
             ("laptop", "/w/two", "a", 64.0), ("laptop", "/w/checkout", None, 48.0),
             ("laptop", "/w/checkout", "feature-y", 8.0), ("laptop", "/w/none", None, 4.0),
             ("laptop", "/w/one", "feature-x", 3.0)])

    def test_folders_of_one_machine_that_end_alike_are_named_with_parent_parts(self):
        self.session("s1", 32.0, cwd="/w/alpha/app")
        self.session("s2", 16.0, cwd="/w/beta/app")
        self.session("s3", 8.0, cwd="/x/beta/app/")
        self.session("s4", 4.0, cwd="/w/alpha/app", branch="feature-y")
        self.session("s5", 2.0, cwd="/w/other")
        self.session("s6", 1.0, cwd="/elsewhere/app", machine="buildbox")
        self.assertEqual([(row["machine"], row["folder"], row["branch"]) for row in self.tasks()["rows"]],
                         [("laptop", "alpha/app", "feature-x"), ("laptop", "w/beta/app", "feature-x"),
                          ("laptop", "x/beta/app", "feature-x"), ("laptop", "alpha/app", "feature-y"),
                          ("laptop", "other", "feature-x"), ("buildbox", "app", "feature-x")])
        # The name comes from all tasks: a row keeps it when the limit hides the folder that ends alike.
        self.assertEqual([row["folder"] for row in self.tasks(limit=1)["rows"]], ["alpha/app"])

    def test_sessions_without_a_folder_are_one_task_per_machine(self):
        self.session("s1", cwd=None, branch="feature-x")
        self.session("s2", cwd="", branch=None)
        rows.call(self.conn, thread="not-in-threads")
        self.session("s3", cwd=None, machine="buildbox")
        self.assertEqual([(row["machine"], row["cwd"], row["folder"], row["branch"], row["sessions"])
                          for row in self.tasks()["rows"]],
                         [("laptop", None, None, None, 3), ("buildbox", None, None, None, 1)])

    def test_figures_cover_the_calls_in_the_range_with_the_agents(self):
        self.session("main-1", 1.0, ts=MIDNIGHT - 60)
        # The agent works in another folder: it still counts for the folder of the main thread.
        rows.agent(self.conn, "agent-1", cwd="/tmp/copy", branch="main")
        rows.call(self.conn, thread="agent-1", cost=5.0, model="claude-haiku-5-5", ts=MIDNIGHT + 60)
        rows.call(self.conn, cost=None, model="mystery-1", ts=MIDNIGHT + 90)
        rows.call(self.conn, cost=100.0, ts=START - 1)
        rows.prompt(self.conn)
        rows.prompt(self.conn, ts=START - 1)
        row, = self.tasks()["rows"]
        self.assertEqual((row["cost"], row["main_cost"], row["sub_cost"]), (6.0, 1.0, 5.0))
        self.assertEqual((row["turns"], row["calls"], row["unpriced_calls"], row["days"]), (1, 3, 1, 2))
        self.assertEqual((row["first_ts"], row["last_ts"]), (MIDNIGHT - 60, MIDNIGHT + 90))
        self.assertEqual(row["models"], [{"model": "claude-haiku-5-5", "cost": 5.0},
                                         {"model": "claude-opus-5-6", "cost": 1.0},
                                         {"model": "mystery-1", "cost": 0.0}])
        self.assertEqual(self.tasks()["total"],
                         {"sessions": 1, "turns": 1, "calls": 3, "cost": 6.0, "unpriced_calls": 1})

    def test_events_count_in_the_range_and_links_count_always(self):
        self.session("main-1")
        self.session("s2")
        self.session("s3", branch="feature-y")
        rows.agent(self.conn, "agent-1")
        for kind in ("interrupt", "tool_error", "tool_error", "api_error", "compaction"):
            rows.event(self.conn, kind, thread="agent-1")
            rows.event(self.conn, kind, ts=START - 1)
        link = "https://example.com/pr/"
        rows.event(self.conn, "pr_link", thread="s2", s=link + "2", n=2, ts=NOW - 50)
        rows.event(self.conn, "pr_link", thread="agent-1", s=link + "1", ts=NOW - 90 * DAY)
        rows.event(self.conn, "pr_link", thread="s2", s=link + "1", n=1, ts=NOW - 80 * DAY)
        rows.event(self.conn, "pr_link", thread="s3", s=link + "3", n=3)
        row = by(self.tasks()["rows"], "feature-x", "branch")
        self.assertEqual((row["interrupted"], row["tool_errors"], row["api_errors"], row["compactions"]), (1, 2, 1, 1))
        self.assertEqual(row["prs"], [{"url": link + "1", "number": 1}, {"url": link + "2", "number": 2}])

    def test_a_link_without_a_time_comes_last(self):
        self.session("main-1")
        for number, ts in ((1, None), (2, NOW - 50)):
            rows.event(self.conn, "pr_link", s="https://example.com/pr/%d" % number, n=number, ts=ts)
        row, = self.tasks()["rows"]
        self.assertEqual([link["number"] for link in row["prs"]], [2, 1])

    def test_a_top_session_says_how_many_calls_have_no_price(self):
        self.session("s1", cost=None)
        rows.call(self.conn, thread="s1", cost=None)
        self.session("s2")
        row, = self.tasks()["rows"]
        self.assertEqual({top["id"]: top["unpriced_calls"] for top in row["top_sessions"]}, {"s1": 2, "s2": 0})

    def test_limit_and_top_sessions(self):
        for number in range(7):
            self.session("s%d" % number, cost=float(number))
        self.session("small", cost=0.5, branch="feature-y")
        result = self.tasks(limit=1)
        self.assertEqual((len(result["rows"]), result["tasks"], result["total"]["cost"]), (1, 2, 21.5))
        top = result["rows"][0]["top_sessions"]
        self.assertEqual([row["id"] for row in top], ["s6", "s5", "s4", "s3", "s2"])
        self.assertEqual(top[0], {"id": "s6", "tool": "claude", "title": "Title s6", "cost": 6.0, "turns": 0,
                                  "last_ts": NOW - 3600, "unpriced_calls": 0})


class RoutingTest(ReportCase):
    def routing(self, start=START, end=END, **options):
        return reports.routing(self.conn, start, end, **options)

    def run_of(self, number, ts=NOW - 3600, req_model=None, req_effort=None, agent=None, **values):
        """One agent run with one call. ``agent`` holds values of its thread."""
        agent = dict(agent or {})
        tool = agent.get("tool", "claude")
        rows.agent(self.conn, "agent-%d" % number, spawn="toolu_%d" % number, **agent)
        rows.spawn(self.conn, id="toolu_%d" % number, tool=tool, req_model=req_model, req_effort=req_effort)
        rows.call(self.conn, **dict(dict(thread="agent-%d" % number, ts=ts, tool=tool,
                                         machine=agent.get("machine", "laptop")), **values))

    def verdicts(self, name="model", **options):
        row, = self.routing(**options)["agents"]
        return {verdict: count for verdict, count in row[name].items() if count}

    def test_verdict_uses_the_definition_in_force_when_the_run_started(self):
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 5000, model="opus", current=0)
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 1000, model="haiku")
        self.run_of(1, ts=NOW - 6000)   # before the first row
        self.run_of(2, ts=NOW - 5000)   # opus was defined, opus ran
        self.run_of(3, ts=NOW - 1001)
        self.run_of(4, ts=NOW - 1000)   # haiku was defined, opus ran
        self.assertEqual(self.verdicts(), {"none": 1, "match": 2, "mismatch": 1})
        row, = self.routing()["agents"]
        self.assertEqual(row["defined"], {"model": "haiku", "effort": None, "path": "/home/alex/.claude/searcher",
                                          "since": NOW - 1000})
        self.assertEqual(self.routing(end=NOW - 1000.5)["agents"][0]["defined"]["model"], "opus")

    def test_a_run_keeps_the_verdict_of_its_start(self):
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 5000, model="opus")
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 1000, model="haiku")
        self.run_of(1, ts=NOW - 2000)
        rows.call(self.conn, thread="agent-1", ts=NOW - 500)
        self.assertEqual(self.verdicts(), {"match": 1})

    def test_removed_definition_ends_when_it_was_last_seen(self):
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 5000, last_seen=NOW - 3000, current=0, model="opus")
        self.run_of(1, ts=NOW - 4000)
        self.run_of(2, ts=NOW - 2000)
        self.assertEqual(self.verdicts(), {"match": 1, "none": 1})
        self.assertIsNone(self.routing()["agents"][0]["defined"])

    def test_override_and_mismatch(self):
        rows.definition(self.conn, "agent:searcher", model="sonnet", effort="HIGH")
        self.run_of(1, cost=1.0, model="claude-sonnet-5-6", req_model="opus")      # got the defined one
        self.run_of(2, cost=2.0, req_model="opus", req_effort="low", effort="low")
        self.run_of(3, cost=4.0)
        self.run_of(4, cost=8.0, req_model="haiku", req_effort="low", effort="max")
        row, = self.routing()["agents"]
        self.assertEqual(row["model"], {"match": 1, "override": 1, "mismatch": 2, "none": 0})
        self.assertEqual(row["effort"], {"match": 2, "override": 1, "mismatch": 1, "none": 0})
        self.assertEqual((row["mismatch_cost"], row["override_cost"], row["cost"]), (12.0, 2.0, 15.0))

    def test_calls_of_a_mixed_run_count_for_their_own_model_and_the_lead_gives_the_verdict(self):
        rows.definition(self.conn, "agent:searcher", model="cheap")
        self.run_of(1, model="cheap", cost=0.25)
        self.run_of(2, model="cheap", cost=0.25)
        for model, cost in (("cheap", 0.25), ("expensive", 8.0), ("new-model", None)):
            rows.call(self.conn, thread="agent-2", model=model, cost=cost)
        result = self.routing()
        row, = result["agents"]
        self.assertEqual(row["model"], {"match": 1, "override": 0, "mismatch": 1, "none": 0})
        self.assertEqual((row["mixed"], row["mismatch_cost"]), (1, 8.5))
        self.assertEqual(row["actual"], [
            {"model": "expensive", "effort": "high", "runs": 1, "used_in": 1, "mixed": 1, "calls": 1, "cost": 8.0,
             "unpriced_calls": 0},
            {"model": "cheap", "effort": "high", "runs": 1, "used_in": 2, "mixed": 0, "calls": 3, "cost": 0.75,
             "unpriced_calls": 0},
            {"model": "new-model", "effort": "high", "runs": 0, "used_in": 1, "mixed": 0, "calls": 1, "cost": 0.0,
             "unpriced_calls": 1}])
        self.assertEqual(result["unpriced"], [{"model": "new-model", "calls": 1}])

    def test_main_shares_are_unknown_when_one_side_has_no_price(self):
        rows.definition(self.conn, "default:main", model="new-model")
        rows.call(self.conn, model="new-model", cost=None)
        rows.call(self.conn, cost=2.0)
        row, = self.routing()["main"]
        self.assertEqual((row["other_cost"], row["other_share"]), (2.0, None))
        self.assertEqual([(item["model"], item["share"], item["unpriced_calls"]) for item in row["by_model"]],
                         [("claude-opus-5-6", 1.0, 0), ("new-model", None, 1)])

    def test_no_verdict_without_a_value_to_compare(self):
        rows.definition(self.conn, "agent:searcher", model="inherit", effort=None)
        self.run_of(1)
        self.assertEqual((self.verdicts(), self.verdicts("effort")), ({"none": 1}, {"none": 1}))
        self.conn.execute("UPDATE definitions SET effort = 'high'")
        self.conn.execute("UPDATE calls SET effort = NULL")
        self.conn.commit()
        self.assertEqual(self.verdicts("effort"), {"none": 1})

    def test_checked_counts_each_run_with_any_verdict_once(self):
        rows.definition(self.conn, "agent:searcher", model="opus", effort="high")
        self.run_of(1)                             # both
        self.run_of(2, effort=None)                # the model alone
        self.run_of(3, model=None)                 # the effort alone
        self.run_of(4, model=None, effort=None)
        self.run_of(5, ts=NOW - 40 * DAY)
        row, = self.routing(start=NOW - 50 * DAY)["agents"]
        self.assertEqual((row["runs"], row["model"]["none"], row["effort"]["none"], row["checked"]), (5, 3, 3, 3))

    def test_definition_counts_only_for_its_machine_and_tool(self):
        rows.definition(self.conn, "agent:searcher", model="opus", machine="buildbox")
        rows.definition(self.conn, "agent:searcher", model="opus", tool="codex")
        self.run_of(1)
        self.run_of(2, agent={"machine": "buildbox"})
        found = {row["machine"]: row["model"] for row in self.routing()["agents"]}
        self.assertEqual((found["laptop"]["none"], found["buildbox"]["match"]), (1, 1))
        self.assertEqual([row["machine"] for row in self.routing(machine="buildbox")["agents"]], ["buildbox"])
        self.assertEqual([row["tool"] for row in self.routing(tool="codex")["definitions"]], ["codex"])

    def test_agent_rows_hold_runs_that_started_in_the_range(self):
        self.run_of(1, ts=START - 10)
        rows.call(self.conn, thread="agent-1", ts=START + 10)
        self.assertEqual(self.routing()["agents"], [])
        self.run_of(2, ts=START, cost=2.0, req_model="opus", req_effort="high")
        rows.call(self.conn, thread="agent-2", ts=END + 10, cost=3.0)
        self.run_of(3, cost=1.0, effort="low")
        row, = self.routing()["agents"]
        self.assertEqual((row["agent_type"], row["runs"], row["calls"], row["cost"]), ("searcher", 2, 3, 6.0))
        self.assertEqual(row["requested"], [{"model": "opus", "effort": "high", "runs": 1},
                                            {"model": None, "effort": None, "runs": 1}])
        self.assertEqual(row["actual"], [
            {"model": "claude-opus-5-6", "effort": "high", "runs": 1, "used_in": 1, "mixed": 0, "calls": 2,
             "cost": 5.0, "unpriced_calls": 0},
            {"model": "claude-opus-5-6", "effort": "low", "runs": 1, "used_in": 1, "mixed": 0, "calls": 1,
             "cost": 1.0, "unpriced_calls": 0}])

    def test_runs_without_a_type_are_one_row(self):
        self.run_of(1, agent={"agent_type": None})
        self.run_of(2, agent={"agent_type": None, "kind": "guardian"})
        row, = self.routing()["agents"]
        self.assertEqual((row["agent_type"], row["runs"], row["defined"], row["model"]["none"]), (None, 2, None, 2))

    def test_main_calls_against_the_default_of_their_time(self):
        rows.definition(self.conn, "default:main", mtime=MIDNIGHT - 1000, model="opus[1m]", effort="high", current=0)
        rows.definition(self.conn, "default:main", mtime=MIDNIGHT + 1000, model="haiku")
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, thread="agent-1", cost=100.0)
        rows.call(self.conn, ts=MIDNIGHT - 2000, cost=1.0)                               # no default known yet
        rows.call(self.conn, ts=MIDNIGHT - 500, cost=2.0, effort="low")                  # opus is the default
        rows.call(self.conn, ts=MIDNIGHT + 500, cost=4.0)
        rows.call(self.conn, ts=MIDNIGHT + 500, cost=8.0, model="claude-haiku-5-5")
        rows.call(self.conn, ts=MIDNIGHT + 2000, cost=16.0, model="claude-haiku-5-5")    # haiku is the default
        rows.call(self.conn, ts=MIDNIGHT + 2000, cost=None, model="mystery-1")
        row, = self.routing()["main"]
        self.assertEqual((row["machine"], row["tool"], row["defined"]["model"]), ("laptop", "claude", "haiku"))
        self.assertEqual((row["calls"], row["unpriced_calls"], row["cost"]), (6, 1, 31.0))
        self.assertEqual((row["default_cost"], row["other_cost"], row["none_cost"]), (22.0, 8.0, 1.0))
        self.assertAlmostEqual(row["other_share"], 8 / 30)
        haiku = by(row["by_model"], "claude-haiku-5-5", "model")
        self.assertEqual((haiku["calls"], haiku["cost"], haiku["default_cost"], haiku["other_cost"]),
                         (2, 24.0, 16.0, 8.0))
        self.assertAlmostEqual(haiku["share"], 24 / 31)
        self.assertEqual([(item["effort"], item["calls"], item["cost"]) for item in row["by_effort"]],
                         [("high", 5, 29.0), ("low", 1, 2.0)])
        first, second = row["by_day"]
        self.assertEqual(first, {"day": "2027-01-14", "cost": 3.0, "default_cost": 2.0, "other_cost": 0.0,
                                 "none_cost": 1.0, "models": {"claude-opus-5-6": 3.0}})
        self.assertEqual((second["day"], second["models"]),
                         ("2027-01-15", {"claude-opus-5-6": 4.0, "claude-haiku-5-5": 24.0, "mystery-1": 0.0}))

    def test_main_without_a_model_in_the_definition_has_no_verdict(self):
        rows.definition(self.conn, "default:main", model=None, effort="high")
        rows.call(self.conn, cost=2.0)
        row, = self.routing()["main"]
        self.assertEqual((row["none_cost"], row["other_share"], row["defined"]["effort"]), (2.0, None, "high"))

    def test_definitions_are_listed_newest_first(self):
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 500, model="opus", current=0)
        rows.definition(self.conn, "agent:searcher", mtime=NOW - 100, model="sonnet")
        rows.definition(self.conn, "agent:gone", mtime=NOW - 900, last_seen=NOW - 800, current=0)
        rows.definition(self.conn, "agent:later", mtime=NOW + 900)
        found = json.loads(json.dumps(self.routing()["definitions"], allow_nan=False))
        self.assertEqual([(row["name"], row["model"], row["current"], row["in_force"]) for row in found],
                         [("later", None, True, False), ("searcher", "sonnet", True, True),
                          ("searcher", "opus", False, False), ("gone", None, False, False)])


class HealthTest(ReportCase):
    def health(self):
        return reports.health(self.conn, now=NOW)

    def test_files_mirrors_unpriced_and_loose_calls(self):
        rows.machine(self.conn)
        rows.file(self.conn, "/a", bad_lines=2)
        rows.file(self.conn, "/b", skipped="no zstd", lines=None)
        rows.thread(self.conn, "main-1", stub=1)
        rows.call(self.conn, cost=1.0)
        rows.call(self.conn, cost=3.0, root_prompt="p1", machine="mirror:ssh-abc")
        rows.call(self.conn, cost=None, root_prompt="p1", model="mystery-1", in_tok=5, out_tok=6)
        result = self.health()
        self.assertEqual(result["files"], [{"machine": "laptop", "tool": "claude", "files": 2, "lines": 10,
                                            "bad_lines": 2, "skipped": {"no zstd": 1}}])
        self.assertEqual(result["mirrors"], [{"name": "mirror:ssh-abc", "calls": 1, "cost": 3.0}])
        self.assertEqual(result["unpriced"], [{"model": "mystery-1", "calls": 1, "tokens": 11}])
        self.assertEqual(result["no_prompt"], {"calls": 1, "cost": 1.0, "share": 0.25})
        self.assertEqual((result["stubs"], result["store"]["rows"]["calls"], result["store"]["schema"]),
                         (1, 3, str(store.SCHEMA_VERSION)))

    def changes(self):
        return [(row["machine"], row["tool"], row["files"], row["calls"], row["empty"])
                for row in self.health()["format_changes"]]

    def test_changed_transcripts_without_calls_are_a_format_change(self):
        for number in range(5):
            rows.file(self.conn, "/codex/%d" % number, tool="codex", lines=50, mtime=NOW - 3600)
            rows.file(self.conn, "/old/%d" % number, tool="antigravity", lines=50, mtime=NOW - 5 * DAY)
            rows.file(self.conn, "/short/%d" % number, machine="buildbox", lines=3, mtime=NOW - 3600)
            rows.file(self.conn, "/claude/%d" % number, lines=50, mtime=NOW - 3600)
        rows.call(self.conn, tool="codex", ts=NOW - 9 * DAY)
        rows.call(self.conn, machine="mirror:ssh-abc", mirror="laptop:ssh-abc")  # a copy that laptop has
        self.assertEqual(self.changes(), [("laptop", "codex", 5, 0, 0)])
        rows.call(self.conn, tool="codex")
        self.assertEqual(self.changes(), [])

    def test_calls_without_token_counts_are_a_format_change(self):
        for number in range(20):
            rows.call(self.conn, out_tok=0 if number < 10 else 5)
            rows.call(self.conn, tool="codex", in_tok=0 if number < 9 else 5)
        self.assertEqual(self.changes(), [("laptop", "claude", 0, 20, 10)])

    def test_definitions_counts_current_rows_and_shows_a_machine_without_any(self):
        rows.file(self.conn, "/a")
        rows.file(self.conn, "/b", machine="buildbox")
        rows.file(self.conn, "/c", machine="buildbox", tool="antigravity")  # a tool without definition files
        rows.definition(self.conn, "agent:searcher", mtime=1.0, current=0)
        rows.definition(self.conn, "agent:searcher", mtime=2.0)
        rows.definition(self.conn, "default:main")
        rows.definition(self.conn, "default:main", tool="codex")
        self.assertEqual(self.health()["definitions"], [
            {"machine": "buildbox", "tool": "claude", "count": 0}, {"machine": "laptop", "tool": "claude", "count": 2},
            {"machine": "laptop", "tool": "codex", "count": 1}])

    def test_cost_check_compares_whole_session_and_main_thread(self):
        rows.thread(self.conn, "main-1", reported_cost=4.0)
        rows.thread(self.conn, "main-2", reported_cost=9.0)  # no calls in the store: not compared
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, cost=3.0)
        rows.call(self.conn, cost=1.0, thread="agent-1")
        check = self.health()["cost_check"]
        self.assertEqual((check["session"]["n"], check["session"]["median"], check["main"]["median"]), (1, 1.0, 0.75))

    def test_cost_check_leaves_out_sessions_with_unpriced_calls(self):
        for number, cost in ((1, 3.0), (2, None)):
            rows.thread(self.conn, "main-%d" % number, reported_cost=4.0)
            rows.call(self.conn, thread="main-%d" % number, cost=cost)
        rows.agent(self.conn, "agent-1")
        rows.call(self.conn, thread="agent-1", cost=None)
        check = self.health()["cost_check"]
        self.assertEqual((check["main"]["n"], check["main"]["unpriced"], check["main"]["median"]), (1, 1, 0.75))
        self.assertEqual((check["session"]["n"], check["session"]["unpriced"], check["session"]["median"]),
                         (0, 2, None))


    def test_what_a_sync_could_not_read_and_a_sync_that_did_not_finish(self):
        rows.machine(self.conn, last_full_at=NOW - 500, notes='["folder not read: /p (PermissionError)"]')
        rows.machine(self.conn, "buildbox", kind="ssh", notes="not json")
        rows.file(self.conn, "/gone", skipped="no zstd", lines=None, seen_at=NOW - 900)   # before the full read
        rows.file(self.conn, "/still", skipped="no zstd", lines=None, seen_at=NOW - 400)
        rows.file(self.conn, "/other", skipped="no zstd", lines=None, seen_at=NOW - 900, machine="buildbox")
        result = self.health()
        self.assertEqual([(row["name"], row["notes"], row["last_full_at"]) for row in result["machines"]],
                         [("laptop", ["folder not read: /p (PermissionError)"], NOW - 500), ("buildbox", [], None)])
        self.assertEqual([(row["machine"], row["files"], row["skipped"]) for row in result["files"]],
                         [("buildbox", 1, {"no zstd": 1}), ("laptop", 2, {"no zstd": 1})])
        self.assertFalse(result["unfinished_sync"])
        self.conn.execute("INSERT INTO meta (key, value) VALUES ('unfinished_sync', '1')")
        self.assertTrue(self.health()["unfinished_sync"])

    def test_files_of_a_removed_machine_count_and_are_not_shown_as_skipped(self):
        rows.file(self.conn, "/a", machine="removed", bad_lines=2)
        for path, seen_at in (("/b", NOW), ("/c", None)):
            rows.file(self.conn, path, machine="removed", skipped="no zstd", lines=None, seen_at=seen_at)
        self.assertEqual(self.health()["files"], [{"machine": "removed", "tool": "claude", "files": 3, "lines": 10,
                                                   "bad_lines": 2, "skipped": {}}])

    def test_calls_without_a_time_are_counted(self):
        rows.call(self.conn, cost=1.0)
        rows.call(self.conn, cost=2.5, ts=None)
        rows.call(self.conn, cost=None, ts=None)
        self.assertEqual(self.health()["no_time"], {"calls": 2, "cost": 2.5})
        self.conn.execute("DELETE FROM calls WHERE ts IS NULL")
        self.assertEqual(self.health()["no_time"], {"calls": 0, "cost": 0.0})


class NoTimeTest(ReportCase):
    """A stored call can be without a time. It is in no range, but it belongs to the turn of its prompt."""

    def setUp(self):
        super().setUp()
        rows.machine(self.conn)
        rows.thread(self.conn, "main-1")
        rows.agent(self.conn, "agent-1", spawn="toolu_1")
        rows.spawn(self.conn, id="toolu_1")
        self.prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=self.prompt, ts=NOW - 3500, cost=1.0)
        rows.call(self.conn, root_prompt=self.prompt, ts=None, model="claude-sonnet-5-6", cost=2.0)
        rows.call(self.conn, root_prompt=self.prompt, ts=NOW - 3400, thread="agent-1", cost=4.0)
        rows.call(self.conn, root_prompt=self.prompt, ts=None, thread="agent-1", effort="low", cost=8.0)

    def test_a_turn_counts_it_and_takes_its_times_from_the_other_calls(self):
        turn = self.only_turn(self.prompt)
        self.assertEqual((turn["cost"], turn["calls"], turn["duration_s"]), (15.0, 4, 100.0))

    def test_an_agent_run_counts_it_and_takes_its_times_from_the_other_calls(self):
        run = self.only_run()
        self.assertEqual((run["cost"], run["calls"], run["start_ts"], run["duration_s"]), (12.0, 2, NOW - 3400, 0.0))

    def test_a_turn_or_an_agent_with_no_timed_call_has_no_duration(self):
        self.conn.execute("UPDATE calls SET ts = NULL WHERE thread = 'main-1'")
        self.conn.execute("UPDATE calls SET ts = NULL WHERE thread = 'agent-1' AND effort = 'high'")
        turn = self.only_turn(self.prompt)
        self.assertEqual((turn["cost"], turn["duration_s"], turn["maybe_corrected"]), (15.0, None, False))
        self.assertEqual(reports.agents(self.conn, START, END)["runs"], [], "no call of the agent is in the range")

    def test_every_report_of_the_range_still_works(self):
        for report in (reports.summary, reports.models, reports.sessions, reports.tasks, reports.routing,
                       reports.features, reports.efficiency):
            report(self.conn, START, END)
        self.assertEqual(reports.sessions(self.conn, START, END)["rows"][0]["cost"], 5.0)
        json.dumps(reports.dashboard(self.conn, 7, now=NOW))


class AntigravitySubagentTest(ReportCase):
    """A conversation that starts a subagent, which starts one too, as the collector gives them."""

    def setUp(self):
        super().setUp()
        self.tool = {"tool": "antigravity"}
        rows.price(self.conn, "gemini-")
        rows.thread(self.conn, "conv-1", root_thread=None, **self.tool)
        for number, ts in ((1, NOW - 1000), (2, NOW - 500)):
            rows.prompt(self.conn, id="conv-1:%d" % number, thread="conv-1", ts=ts, root_prompt=None, **self.tool)
        self.call("conv-1", NOW - 990, prompt="conv-1:1")
        self.subagent("conv-2", "conv-1", NOW - 990, prompt="conv-1:1", agent_type="research", label="Look for callers",
                      req_model="pro")
        self.subagent("conv-3", "conv-2", NOW - 450, agent_type="self", label="Read one file")  # after the next prompt
        derive.derive(self.conn)

    def call(self, thread, ts, **values):
        rows.call(self.conn, thread=thread, ts=ts, model="gemini-4-neon", in_tok=250_000, out_tok=0, cost=None,
                  **dict(self.tool, **values))

    def subagent(self, thread, maker, ts, **values):
        rows.spawn(self.conn, thread=maker, ts=ts, kind="antigravity_agent", child=thread, **dict(self.tool, **values))
        rows.agent(self.conn, thread, parent=maker, root_thread=None, agent_type=None, **self.tool)
        self.call(thread, ts + 5)
        self.call(thread, ts + 10, effort=None)

    def test_calls_belong_to_the_turn_and_the_session_of_the_parent(self):
        first, second = self.turns(sort="time")["rows"]
        self.assertEqual((first["cost"], first["main_cost"], first["sub_cost"], first["agents"]), (5.0, 1.0, 4.0, 2))
        self.assertEqual((second["cost"], second["calls"]), (0.0, 0))
        session, = reports.sessions(self.conn, START, END)["rows"]
        self.assertEqual((session["id"], session["agents"], session["sub_cost"]), ("conv-1", 2, 4.0))
        self.assertEqual({row["key"]: row["calls"] for row in self.summary()["by_role"]}, {"main": 1, "sub": 4})
        self.assertEqual(reports.features(self.conn, START, END)["sub_share"], 0.8)

    def test_runs_have_the_type_and_the_label_of_their_spawn(self):
        result = reports.agents(self.conn, START, END)
        self.assertEqual({(run["id"], run["agent_type"], run["label"], run["req_model"]) for run in result["runs"]},
                         {("conv-2", "research", "Look for callers", "pro"), ("conv-3", "self", "Read one file", None)})
        self.assertEqual({(run["model"], run["session"], run["turn"], run["failed"]) for run in result["runs"]},
                         {("gemini-4-neon", "conv-1", "conv-1:1", False)})
        self.assertEqual({row["agent_type"] for row in result["types"]}, {"research", "self"})
        self.assertEqual(result["mismatch"], [])
        self.assertEqual(reports.features(self.conn, START, END)["spawns"],
                         [{"tool": "antigravity", "kind": "antigravity_agent", "count": 2, "background": 0}])

    def test_routing_shows_them_without_a_verdict(self):
        row = by(reports.routing(self.conn, START, END)["agents"], "research", "agent_type")
        self.assertEqual((row["tool"], row["runs"], row["defined"], row["checked"]), ("antigravity", 1, None, 0))
        self.assertEqual((row["model"]["none"], row["effort"]["none"]), (1, 1))
        self.assertEqual(row["requested"], [{"model": "pro", "effort": None, "runs": 1}])


class DashboardTest(ReportCase):
    def test_sections_and_json(self):
        rows.machine(self.conn)
        rows.price(self.conn, "claude-")
        rows.thread(self.conn, "main-1")
        rows.agent(self.conn, "agent-1", run="wf_1")
        prompt = rows.prompt(self.conn)
        rows.call(self.conn, root_prompt=prompt, cost=1.0)
        rows.call(self.conn, root_prompt=prompt, thread="agent-1", machine="buildbox", cost=2.0)
        rows.call(self.conn, ts=NOW - 20 * DAY, cost=4.0)
        for days, cost in ((7, 3.0), (30, 7.0), (60, 7.0)):
            data = json.loads(json.dumps(reports.dashboard(self.conn, days=days, now=NOW), allow_nan=False))
            self.assertEqual(data["summary"]["totals"]["cost"], cost)
            self.assertEqual(data["overview"], json.loads(json.dumps(reports.overview(self.conn, now=NOW))))
        self.assertEqual(data["meta"]["machines_available"], ["buildbox", "laptop"])
        self.assertEqual(data["meta"]["tz"], "UTC")
        for name, report in reports.REPORTS.items():
            self.assertEqual(set(data[name]), set(report(self.conn, START, END)), name)

    def test_empty_store(self):
        data = reports.dashboard(self.conn, now=NOW)
        self.assertEqual((data["summary"]["totals"]["calls"], data["meta"]["days"]), (0, 7))
        self.assertEqual((data["tasks"]["rows"], data["routing"]["agents"], data["routing"]["main"]), ([], [], []))
        self.assertIsNone(data["efficiency"]["cache"]["overall"])

    def test_reports_leave_no_temporary_tables(self):
        reports.dashboard(self.conn, now=NOW)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0], 0)
        self.assertFalse(self.conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
