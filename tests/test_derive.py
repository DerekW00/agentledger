import _path  # noqa: F401

import unittest

from agentledger import derive, prices, store


class DeriveCase(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)
        prices.load_prices(self.conn)

    def add(self, table, record_id, tool="claude", **fields):
        fields = dict({"tool": tool, "id": record_id, "machine": "laptop"}, **fields)
        self.conn.execute("INSERT INTO {} ({}) VALUES ({})".format(
            table, ", ".join(fields), ", ".join("?" * len(fields))), tuple(fields.values()))

    def derive(self):
        self.conn.commit()
        derive.derive(self.conn)

    def column(self, table, column):
        return {row["id"]: row[column] for row in self.conn.execute("SELECT * FROM {}".format(table))}


class AntigravityTest(DeriveCase):
    def test_turns_and_costs_work_as_for_the_other_tools(self):
        prices.load_prices(self.conn, {"gemini-x": {"input": 2.0, "output": 10.0, "cache_read": 1.0}})
        self.add("threads", "c1", tool="antigravity", kind="main")
        for step, ts in ((0, 10.0), (5, 20.0)):
            self.add("prompts", "c1:%d" % step, tool="antigravity", thread="c1", ts=ts, origin="human")
        for step, prompt, ts in ((1, "c1:0", 11.0), (6, "c1:5", 21.0), (7, None, 22.0)):
            self.add("calls", "c1:%d" % step, tool="antigravity", thread="c1", prompt=prompt, ts=ts, model="gemini-x",
                     in_tok=1_000_000, cr_tok=2_000_000, out_tok=100_000)
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"c1:1": "c1:0", "c1:6": "c1:5", "c1:7": "c1:5"})
        self.assertEqual(self.column("calls", "cost"), {"c1:1": 5.0, "c1:6": 5.0, "c1:7": 5.0})
        self.assertEqual(self.column("threads", "root_thread"), {"c1": "c1"})


class ThreadTest(DeriveCase):
    def test_root_thread(self):
        self.add("threads", "main", kind="main")
        self.add("threads", "a1", kind="agent", parent="main")
        self.add("threads", "a2", kind="agent", parent="a1")
        self.add("threads", "a3", kind="workflow_agent", parent="a2")
        self.add("threads", "orphan", kind="agent", parent="not_synced")
        self.add("threads", "orphan_child", kind="agent", parent="orphan")
        self.add("threads", "resumed", kind="main", parent="not_synced")
        self.add("threads", "lone_stub", stub=1)
        self.add("threads", "main", tool="codex", kind="agent", parent="elsewhere")
        self.derive()
        roots = {(row["tool"], row["id"]): row["root_thread"] for row in self.conn.execute("SELECT * FROM threads")}
        self.assertEqual(roots, {
            ("claude", "main"): "main", ("claude", "a1"): "main", ("claude", "a2"): "main", ("claude", "a3"): "main",
            ("claude", "orphan"): "not_synced", ("claude", "orphan_child"): "not_synced",
            ("claude", "resumed"): "resumed", ("claude", "lone_stub"): "lone_stub",
            ("codex", "main"): "elsewhere"})

    def test_root_thread_moves_when_the_parent_arrives(self):
        self.add("threads", "agent", kind="agent", parent="middle")
        self.derive()
        self.add("threads", "middle", kind="agent", parent="main")
        self.add("threads", "main", kind="main")
        self.derive()
        self.assertEqual(self.column("threads", "root_thread")["agent"], "main")

    def test_parent_cycle_ends(self):
        self.add("threads", "a", kind="agent", parent="b")
        self.add("threads", "b", kind="agent", parent="c")
        self.add("threads", "c", kind="agent", parent="b")
        self.add("threads", "self", kind="agent", parent="self")
        self.derive()
        self.assertEqual(self.column("threads", "root_thread"), {"a": "b", "b": "b", "c": "b", "self": "self"})

    def test_span_covers_calls_and_prompts(self):
        self.add("threads", "t1", kind="main", first_ts=1, last_ts=2)
        self.add("threads", "quiet", kind="main", first_ts=1, last_ts=2)
        self.add("prompts", "p1", thread="t1", ts=10)
        self.add("calls", "c1", thread="t1", ts=12)
        self.add("calls", "c2", thread="t1", ts=30)
        self.add("calls", "c3", thread="t1", ts=None)
        self.derive()
        self.assertEqual(self.column("threads", "first_ts"), {"t1": 10, "quiet": 1})
        self.assertEqual(self.column("threads", "last_ts"), {"t1": 30, "quiet": 2})


class PromptRootTest(DeriveCase):
    def test_human_prompt_is_its_own_root_and_others_follow_root_or_time(self):
        self.add("prompts", "h1", thread="t1", ts=10, origin="human", root="h0")
        self.add("prompts", "h2", thread="t1", ts=20, origin="human")
        self.add("prompts", "note_linked", thread="t1", ts=25, origin="notification", root="h1")
        self.add("prompts", "note_chain", thread="t1", ts=26, origin="auto", root="note_linked")
        self.add("prompts", "note_plain", thread="t1", ts=27, origin="notification")
        self.add("prompts", "note_lost", thread="t1", ts=15, origin="peer", root="not_synced")
        self.add("prompts", "early", thread="t1", ts=5, origin="unknown")
        self.add("prompts", "elsewhere", thread="t2", ts=50, origin="auto")
        self.derive()
        self.assertEqual(self.column("prompts", "root_prompt"), {
            "h1": "h1", "h2": "h2", "note_linked": "h1", "note_chain": "h1", "note_plain": "h2", "note_lost": "h1",
            "early": None, "elsewhere": None})

    def test_root_cycle_ends_and_falls_back_to_the_thread(self):
        self.add("prompts", "h1", thread="t1", ts=1, origin="human")
        self.add("prompts", "a", thread="t1", ts=2, origin="auto", root="b")
        self.add("prompts", "b", thread="t1", ts=3, origin="auto", root="a")
        self.add("prompts", "into", thread="t2", ts=4, origin="auto", root="a")
        self.add("prompts", "self", thread="t2", ts=5, origin="auto", root="self")
        self.derive()
        self.assertEqual(self.column("prompts", "root_prompt"),
                         {"h1": "h1", "a": "h1", "b": "h1", "into": "h1", "self": None})

    def test_codex_child_thread_uses_its_root_thread(self):
        self.add("threads", "main", tool="codex", kind="main")
        self.add("threads", "child", tool="codex", kind="agent", parent="main", label="/root/look")
        self.add("prompts", "turn1", tool="codex", thread="main", ts=10, origin="human")
        self.add("prompts", "turn2", tool="codex", thread="main", ts=50, origin="human")
        self.add("prompts", "task", tool="codex", thread="child", ts=20, origin="task")
        self.add("prompts", "task_linked", tool="codex", thread="child", ts=60, origin="task", root="turn1")
        self.add("calls", "c1", tool="codex", thread="child", prompt="task", ts=55)
        self.derive()
        roots = self.column("prompts", "root_prompt")
        self.assertEqual((roots["task"], roots["task_linked"]), ("turn1", "turn1"))
        self.assertEqual(self.column("calls", "root_prompt"), {"c1": "turn1"})
        self.assertEqual(self.column("threads", "root_prompt"), {"main": None, "child": "turn1"})


class CallRootTest(DeriveCase):
    def setUp(self):
        super().setUp()
        self.add("threads", "main", kind="main")
        self.add("prompts", "h1", thread="main", ts=10, origin="human")
        self.add("prompts", "h2", thread="main", ts=100, origin="human")

    def test_background_agent_stays_with_the_prompt_that_started_it(self):
        self.add("threads", "agent", kind="agent", parent="main", spawn="tool1")
        self.add("spawns", "tool1", thread="main", prompt="h1", ts=12, kind="agent", background=1)
        self.add("calls", "late", thread="agent", prompt="h1", ts=150)
        self.add("events", "late_error", thread="agent", prompt="h1", ts=151, type="tool_error")
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"late": "h1"})
        self.assertEqual(self.column("events", "root_prompt"), {"late_error": "h1"})
        self.assertEqual(self.column("threads", "root_prompt"), {"main": None, "agent": "h1"})

    def test_missing_prompt_falls_back_to_the_latest_human_prompt_of_the_root_thread(self):
        self.add("threads", "agent", kind="agent", parent="main")
        self.add("prompts", "note", thread="main", ts=60, origin="notification")
        cases = {"lost": ("main", "not_synced", 50), "none": ("main", None, 100), "in_agent": ("agent", None, 120),
                 "too_early": ("main", None, 9), "no_time": ("main", None, None),
                 "unknown_thread": ("ghost", None, 120)}
        for table in ("calls", "events"):
            for record_id, (thread, prompt, ts) in cases.items():
                self.add(table, record_id, thread=thread, prompt=prompt, ts=ts)
        self.derive()
        expected = {"lost": "h1", "none": "h2", "in_agent": "h2", "too_early": None, "no_time": None,
                    "unknown_thread": None}
        self.assertEqual(self.column("calls", "root_prompt"), expected)
        self.assertEqual(self.column("events", "root_prompt"), expected)

    def test_agent_rows_without_a_stored_prompt_stay_with_the_prompt_that_started_the_agent(self):
        self.add("threads", "by_spawn", kind="agent", parent="main", spawn="tool1")
        self.add("threads", "by_child", kind="agent", parent="main")
        self.add("threads", "nested", kind="agent", parent="by_spawn", spawn="tool3")
        self.add("spawns", "tool1", thread="main", prompt="h1", ts=12, kind="agent", background=1)
        self.add("spawns", "tool2", thread="main", prompt="h1", ts=13, child="by_child")
        self.add("spawns", "tool3", thread="by_spawn", prompt="not_synced", ts=14)
        cases = {"late": ("by_spawn", None, 150), "lost": ("by_child", "not_synced", 150),
                 "no_time": ("by_spawn", None, None), "spawn_without_a_prompt": ("nested", None, 150)}
        for table in ("calls", "events"):
            for record_id, (thread, prompt, ts) in cases.items():
                self.add(table, record_id, thread=thread, prompt=prompt, ts=ts)
        self.derive()
        # By time alone, the rows at 150 would go to h2, the prompt that the user sent while the agents worked.
        expected = {"late": "h1", "lost": "h1", "no_time": "h1", "spawn_without_a_prompt": "h1"}
        self.assertEqual(self.column("calls", "root_prompt"), expected)
        self.assertEqual(self.column("events", "root_prompt"), expected)

    def test_workflow_agents_stay_with_the_prompt_that_started_the_run(self):
        for thread in ("agent0002", "agent0003"):
            self.add("threads", thread, kind="workflow_agent", parent="main", run="wf_0001")
        self.add("threads", "other_run", kind="workflow_agent", parent="main", run="wf_0002")
        self.add("spawns", "tool2", thread="main", prompt="h1", ts=12, kind="workflow", run="wf_0001", background=1)
        # The time of this one is not known, so it is not taken for the first.
        self.add("spawns", "tool1", thread="main", prompt="h2", ts=None, kind="workflow", run="wf_0001")
        # Only the spawn of a workflow starts the agents of its run.
        self.add("spawns", "tool3", thread="main", prompt="h2", ts=13, kind="agent", run="wf_0001")
        for table in ("calls", "events"):
            for record_id, thread, prompt in (("lost", "agent0002", "not_synced"), ("none", "agent0002", None),
                                              ("other", "other_run", None)):
                self.add(table, record_id, thread=thread, prompt=prompt, ts=105)
        self.derive()
        for table in ("calls", "events"):
            self.assertEqual(self.column(table, "root_prompt"), {"lost": "h1", "none": "h1", "other": "h2"}, table)
        self.assertEqual(self.column("threads", "root_prompt"),
                         {"main": None, "agent0002": "h1", "agent0003": "h1", "other_run": "h2"})

    def test_an_agent_of_a_resumed_workflow_run_belongs_to_the_prompt_that_resumed_it(self):
        self.add("prompts", "h3", thread="main", ts=200, origin="human")
        self.add("spawns", "start", thread="main", prompt="h1", ts=12, kind="workflow", run="wf_0001")
        self.add("spawns", "resume", thread="main", prompt="h3", ts=205, kind="workflow", run="wf_0001")
        # "between" was started by the first start and works on after the next prompt of the user.
        for thread, ts in (("first", 20), ("between", 150), ("resumed", 210), ("no_call", None)):
            self.add("threads", thread, kind="workflow_agent", parent="main", run="wf_0001")
            if ts is not None:
                for table in ("calls", "events"):
                    self.add(table, "of_" + thread, thread=thread, prompt="not_synced", ts=ts)
        self.derive()
        expected = {"of_first": "h1", "of_between": "h1", "of_resumed": "h3"}
        for table in ("calls", "events"):
            self.assertEqual(self.column(table, "root_prompt"), expected, table)
        self.assertEqual(self.column("threads", "root_prompt"),
                         {"main": None, "first": "h1", "between": "h1", "resumed": "h3", "no_call": "h1"})

    def test_a_resume_without_a_stored_prompt_does_not_give_its_agents_to_the_first_start(self):
        self.add("prompts", "h3", thread="main", ts=200, origin="human")
        self.add("spawns", "start", thread="main", prompt="h1", ts=12, kind="workflow", run="wf_0001")
        self.add("spawns", "resume", thread="main", prompt="not_synced", ts=205, kind="workflow", run="wf_0001")
        self.add("threads", "resumed", kind="workflow_agent", parent="main", run="wf_0001")
        self.add("calls", "late", thread="resumed", prompt=None, ts=210)
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"late": "h3"})

    def test_agents_that_agents_started_without_a_prompt_belong_to_the_first_of_the_chain(self):
        # The chain runs against the order of the ids and with it, so that no order of the rows can hide a mistake.
        for prefix, names in (("up", "abc"), ("down", "cba")):
            maker = "main"
            for level, name in enumerate(names):
                thread = "%s_%s" % (prefix, name)
                self.add("threads", thread, kind="agent", parent=maker)
                self.add("spawns", "by_" + thread, thread=maker, prompt=None if level else "h1", ts=12 + 100 * level,
                         kind="antigravity_agent", child=thread)
                if name != "b":  # an agent without a call of its own passes the prompt on
                    self.add("calls", "call_" + thread, thread=thread, ts=113 + 100 * level)
                maker = thread
        self.derive()
        self.assertEqual(set(self.column("calls", "root_prompt").values()), {"h1"})
        self.assertEqual({root for thread, root in self.column("threads", "root_prompt").items() if thread != "main"},
                         {"h1"})
        before = self.conn.total_changes
        derive.derive(self.conn)
        self.assertEqual(self.conn.total_changes, before)

    def test_the_prompt_of_a_maker_is_that_of_its_first_call(self):
        self.add("threads", "maker", kind="agent", parent="main")
        self.add("threads", "made", kind="agent", parent="maker")
        self.add("calls", "first", thread="maker", ts=20)  # no spawn names the maker: its time decides
        self.add("spawns", "s1", thread="maker", ts=110, child="made")
        self.add("calls", "late", thread="made", ts=120)
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"first": "h1", "late": "h1"})

    def test_agents_that_started_each_other_fall_back_to_the_time(self):
        for thread, other in (("a", "b"), ("b", "a"), ("self", "self")):
            self.add("threads", thread, kind="agent", parent="main")
            self.add("spawns", "by_" + other, thread=other, ts=12, child=thread)
            self.add("calls", "call_" + thread, thread=thread, ts=150)
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"call_a": "h2", "call_b": "h2", "call_self": "h2"})

    def test_a_main_thread_has_no_root_prompt(self):
        self.add("threads", "was_agent", kind="main", root_prompt="h1")
        self.add("calls", "c1", thread="main", prompt="h1", ts=20)
        self.derive()
        self.assertEqual(self.column("threads", "root_prompt"), {"main": None, "was_agent": None})

    def test_known_prompt_without_a_root_gives_none(self):
        self.add("prompts", "orphan_note", thread="other", ts=5, origin="notification")
        self.add("calls", "c1", thread="main", prompt="orphan_note", ts=50)
        self.derive()
        self.assertEqual(self.column("calls", "root_prompt"), {"c1": None})

    def test_chain_of_agents(self):
        parent = "main"
        for level in ("a1", "a2", "a3"):
            self.add("threads", level, kind="agent", parent=parent)
            self.add("calls", "call_" + level, thread=level, prompt="h1", ts=120)
            self.add("calls", "bare_" + level, thread=level, ts=130)
            parent = level
        self.derive()
        roots = self.column("calls", "root_prompt")
        self.assertEqual({roots["call_" + level] for level in ("a1", "a2", "a3")}, {"h1"})
        self.assertEqual({roots["bare_" + level] for level in ("a1", "a2", "a3")}, {"h2"})
        self.assertEqual(self.column("threads", "root_prompt"), {"main": None, "a1": "h1", "a2": "h1", "a3": "h1"})

    def test_thread_without_calls_takes_the_prompt_of_its_spawn(self):
        self.add("threads", "by_spawn", kind="agent", parent="main", spawn="tool1")
        self.add("threads", "by_child", kind="agent", parent="main")
        self.add("threads", "unknown", kind="agent", parent="main")
        self.add("spawns", "tool1", thread="main", prompt="h1", ts=12)
        self.add("spawns", "tool2", thread="main", prompt="h2", ts=101, child="by_child")
        self.derive()
        self.assertEqual(self.column("threads", "root_prompt"),
                         {"main": None, "by_spawn": "h1", "by_child": "h2", "unknown": None})

    def test_first_call_decides_the_thread(self):
        self.add("threads", "agent", kind="agent", parent="main")
        self.add("calls", "untimed", thread="agent", prompt="h2")
        self.add("calls", "z_first", thread="agent", prompt="h1", ts=20)
        self.add("calls", "a_second", thread="agent", prompt="h2", ts=110)
        self.derive()
        self.assertEqual(self.column("threads", "root_prompt")["agent"], "h1")


class CodexSpawnTest(DeriveCase):
    def child(self, thread, label, ts=None, parent="main"):
        self.add("threads", thread, tool="codex", kind="agent", parent=parent, label=label, first_ts=ts)

    def spawn(self, record_id, label, ts, **fields):
        self.add("spawns", record_id, **dict({"tool": "codex", "kind": "codex_agent", "thread": "main", "label": label,
                                              "ts": ts}, **fields))

    def children(self):
        """The child thread of each spawn: the one that names the spawn, else the one that the spawn names."""
        found = {row["spawn"]: row["id"] for row in self.conn.execute("SELECT * FROM threads WHERE spawn IS NOT NULL")}
        return {spawn: found.get(spawn, child) for spawn, child in self.column("spawns", "child").items()}

    def test_child_is_found_by_parent_and_label(self):
        self.child("right", "/root/look", 11)
        self.child("other_parent", "/root/look", 11, parent="elsewhere")
        self.child("longer_name", "/root/outlook", 11)
        self.spawn("s1", "look", 10)
        self.spawn("unmatched", "sing", 10)
        self.spawn("known", "look", 10, child="kept")
        self.spawn("other_kind", "look", 10, kind="agent")
        self.derive()
        self.assertEqual(self.children(), {"s1": "right", "unmatched": None, "known": "kept", "other_kind": None})

    def test_same_label_takes_the_closest_later_child(self):
        self.child("first", "/root/look", 11)
        self.child("second", "/root/look", 21)
        self.child("third", "/root/look", 31)
        self.spawn("s1", "look", 10)
        self.spawn("s2", "look", 20)
        self.spawn("s4", "look", 40)
        self.derive()
        self.assertEqual(self.children(), {"s1": "first", "s2": "second", "s4": None})
        self.child("fourth", "/root/look", 41)
        self.derive()
        self.assertEqual(self.children()["s4"], "fourth")

    def test_a_child_that_a_spawn_names_is_never_given_to_another_spawn(self):
        self.spawn("s1", "look", 10)
        self.spawn("s2", "look", 20, child="second")
        self.child("second", "/root/look", 21)
        self.derive()
        self.assertEqual(self.children(), {"s1": None, "s2": "second"})
        self.child("first", "/root/look", 11)
        self.derive()
        self.assertEqual(self.children(), {"s1": "first", "s2": "second"})

    def test_one_child_goes_to_one_spawn_and_moves_when_a_better_one_arrives(self):
        self.spawn("s1", "look", 10)
        self.spawn("s2", "look", 12)
        self.child("second", "/root/look", 14)
        self.derive()
        self.assertEqual(self.children(), {"s1": None, "s2": "second"})
        self.child("first", "/root/look", 13)
        self.derive()
        self.assertEqual(self.children(), {"s1": "first", "s2": "second"})

    def test_a_guess_is_made_again_and_a_link_that_the_transcript_confirms_stays(self):
        self.spawn("s1", "look", 10)
        self.child("late", "/root/look", 20)
        self.derive()
        self.child("early", "/root/look", 11)
        self.derive()
        self.assertEqual(self.children(), {"s1": "early"})
        # The next read of the parent names the child that was the first guess.
        self.conn.execute("UPDATE spawns SET child = 'late'")
        self.derive()
        self.child("earliest", "/root/look", 10.5)
        self.derive()
        self.assertEqual(self.children(), {"s1": "late"})

    def test_of_two_spawns_that_name_one_child_the_closest_before_it_counts(self):
        # An older version stored its guesses in the column of the links from the transcripts.
        self.spawn("s1", "look", 10, child="second")
        self.spawn("s2", "look", 20, child="second")
        self.spawn("s3", "look", 30, child="third")
        self.child("first", "/root/look", 11)
        self.child("second", "/root/look", 21)
        self.child("third", "/root/look", 31)
        self.derive()
        self.assertEqual(self.column("threads", "spawn"), {"first": "s1", "second": "s2", "third": "s3"})

    def test_unknown_times_match_last(self):
        self.spawn("untimed", "look", None)
        self.spawn("s1", "look", 10)
        self.child("known", "/root/look", 11)
        self.child("no_time", "/root/look")
        self.derive()
        self.assertEqual(self.children(), {"untimed": "no_time", "s1": "known"})


class CostTest(DeriveCase):
    def test_cost_matches_the_python_formula(self):
        tokens = {"small": (1_000, 2_000, 3_000, 4_000, 500), "at_100k": (100_000, 0, 0, 0, 500),
                  "over_100k": (100_000, 1, 0, 0, 500), "at_272k": (0, 272_000, 0, 0, 500),
                  "over_272k": (70_000, 70_000, 70_000, 70_000, 500)}
        models = [row["pattern"] for row in self.conn.execute("SELECT pattern FROM prices")]
        expected = {}
        for model in models:
            for name, counts in tokens.items():
                for speed in (None, "fast"):
                    record_id = "{}/{}/{}".format(model, name, speed)
                    self.add("calls", record_id, model=model + "-20261101", speed=speed, in_tok=counts[0],
                             cr_tok=counts[1], cw_tok=counts[2], cw1h_tok=counts[3], out_tok=counts[4])
                    expected[record_id] = prices.cost(prices.price_for(self.conn, model), *counts, speed=speed)
        self.derive()
        costs = self.column("calls", "cost")
        self.assertEqual(set(costs), set(expected))
        for record_id, value in expected.items():
            self.assertAlmostEqual(costs[record_id], value, 9, record_id)

    def test_unpriced_models_have_no_cost_until_a_price_exists(self):
        self.add("calls", "unpriced", model="other-model", in_tok=1_000_000)
        self.add("calls", "no_model", in_tok=1_000_000)
        self.add("calls", "priced", model="claude-opus-5-6", in_tok=1_000_000)
        self.derive()
        self.assertEqual(self.column("calls", "cost"), {"unpriced": None, "no_model": None, "priced": 4.0})
        prices.load_prices(self.conn, {"other": {"input": 7, "output": 1}, "claude-opus-5-6": {"input": 5}})
        self.derive()
        self.assertEqual(self.column("calls", "cost"), {"unpriced": 7.0, "no_model": None, "priced": 5.0})
        prices.load_prices(self.conn)
        self.derive()
        self.assertIsNone(self.column("calls", "cost")["unpriced"])


class RunTest(DeriveCase):
    def fill(self):
        self.add("threads", "main", tool="codex", kind="main")
        self.add("threads", "child", tool="codex", kind="agent", parent="main", label="/root/look")
        self.add("threads", "x", kind="agent", parent="y")
        self.add("threads", "y", kind="agent", parent="x")
        self.add("prompts", "h1", tool="codex", thread="main", ts=1, origin="human")
        self.add("prompts", "task", tool="codex", thread="child", ts=5, origin="task")
        self.add("spawns", "s1", tool="codex", kind="codex_agent", thread="main", prompt="h1", ts=4, label="look")
        self.add("calls", "c1", tool="codex", thread="child", prompt="task", ts=6, model="gpt-6.2-sol", in_tok=333)
        self.add("calls", "c2", thread="x", ts=6, model="other-model", in_tok=333)
        self.add("events", "e1", tool="codex", thread="child", prompt=None, ts=7, type="tool_error")

    def test_second_run_changes_no_row(self):
        self.fill()
        self.derive()
        before = self.conn.total_changes
        derive.derive(self.conn)
        self.assertEqual(self.conn.total_changes, before)
        self.assertEqual(self.column("events", "root_prompt"), {"e1": "h1"})

    def test_no_temp_objects_or_transaction_remain(self):
        self.fill()
        self.derive()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_temp_master").fetchone()[0], 0)
        self.assertFalse(self.conn.in_transaction)

    def test_failure_rolls_everything_back(self):
        self.fill()
        self.conn.execute("CREATE TRIGGER stop BEFORE UPDATE OF cost ON calls BEGIN SELECT RAISE(ABORT, 'stop'); END")
        with self.assertRaises(Exception):
            self.derive()
        self.assertEqual(set(self.column("threads", "root_thread").values()), {None})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_temp_master").fetchone()[0], 0)

    def test_empty_store(self):
        self.derive()


if __name__ == "__main__":
    unittest.main()
