import _path  # noqa: F401
import ast
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import make_fixtures as fx
from agentledger import collector

COLLECTOR = os.path.join(_path.SRC, "agentledger", "collector.py")
SHAPES = {
    "call": "id thread prompt ts model req_model effort in cr cw cw1h out think speed stop tools skill",
    "prompt": "id thread ts origin root text chars command flags",
    "thread": "id kind parent spawn run agent_type label phase cwd branch entry version title first_ts last_ts "
              "reported_cost stub",
    "spawn": "id thread call prompt ts kind agent_type req_model req_effort background label run child status",
    "run": "id thread name status agents duration_ms start_ts",
    "event": "id thread prompt ts type n s",
    "definition": "id scope name model effort path mtime",
}


needs_permissions = unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0,
                                    "needs a user without root rights")
needs_links = unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "needs symbolic links")
needs_fifo = unittest.skipUnless(hasattr(os, "mkfifo"), "needs named pipes")


def fields(record, names):
    return {name: record[name] for name in names.split()}


class TempHome(unittest.TestCase):
    """A test with an empty home folder of its own."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = folder.name

    def records(self, **options):
        return list(collector.collect(home=self.home, **options))

    def claude(self, lines, name=fx.SESSION_1 + ".jsonl", project=fx.PROJECT, **options):
        """Write one Claude transcript as the only file and return its records."""
        fx.write_lines(os.path.join(self.home, ".claude", "projects", project, name), lines)
        return self.records(**options)

    def codex(self, lines, thread=fx.CODEX_MAIN, **options):
        """Write one Codex rollout as the only file and return its records."""
        name = "rollout-2026-01-05T10-00-00-%s.jsonl" % thread
        fx.write_lines(os.path.join(self.home, ".codex", "sessions", name), lines)
        return self.records(**options)


def pick(records, kind, ident=None):
    """The records of one kind, or the single record with an id."""
    found = [r for r in records if r["k"] == kind and (ident is None or r["id"] == ident)]
    if ident is None:
        return found
    assert len(found) == 1, "%d %s records with id %s" % (len(found), kind, ident)
    return found[0]


def by_file(records):
    """Map each path to the records that came before its ``file`` record. Definitions have no such record."""
    result, group = {}, []
    for record in records:
        if record["k"] == "file":
            result[record["path"]] = group
            group = []
        elif record["k"] not in ("hello", "definition", "bye"):
            group.append(record)
    return result


class BuiltHome(unittest.TestCase):
    """The invented home folder, read once."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.facts = fx.build_home(folder.name)
        cls.all = list(collector.collect(home=folder.name))
        cls.files = by_file(cls.all)

    def of(self, name):
        return self.files[self.facts["paths"][name]]


class RunTest(BuiltHome):
    def test_hello_first_bye_last_and_file_after_its_records(self):
        self.assertEqual(self.all[0]["k"], "hello")
        self.assertEqual(self.all[0]["schema"], 1)
        self.assertEqual(self.all[0]["collector"], collector.VERSION)
        self.assertNotIn(".", self.all[0]["host"])
        self.assertEqual(self.all[-1]["k"], "bye")
        self.assertEqual(self.all[-1]["files"], self.facts["files"])
        self.assertEqual(self.all[-1]["records"], sum(len(group) for group in self.files.values())
                         + len(self.facts["definitions"]))
        self.assertEqual(self.all[-2]["k"], "file")

    def test_files_are_visited_in_path_order_and_journal_is_not_read(self):
        paths = [r["path"] for r in pick(self.all, "file")]
        claude = [p for p in paths if "/.claude/" in p]
        self.assertEqual(paths, sorted(claude) + sorted(set(paths) - set(claude)))
        self.assertEqual(set(paths), set(self.facts["paths"].values()))

    def test_file_record_counts(self):
        path = self.facts["paths"]["session_1"]
        record = next(r for r in self.all if r["k"] == "file" and r["path"] == path)
        with open(path, "rb") as handle:
            self.assertEqual(record["lines"], len(handle.readlines()))
        self.assertEqual(fields(record, "tool size mtime bad_lines skipped"), {
            "tool": "claude", "size": os.path.getsize(path), "mtime": self.facts["mtime"], "bad_lines": 0,
            "skipped": None})

    def test_every_record_has_exactly_the_contract_keys(self):
        seen = set()
        for record in self.all:
            if record["k"] in SHAPES:
                seen.add(record["k"])
                source = set() if record["k"] == "definition" else {"mirror", "src_ts"}
                self.assertEqual(set(record), {"k", "tool"} | source | set(SHAPES[record["k"]].split()))
        self.assertEqual(seen, set(SHAPES))

    def test_ids_are_unique_in_a_file(self):
        for path, group in self.files.items():
            ids = [(r["k"], r["id"]) for r in group]
            self.assertEqual(len(ids), len(set(ids)), os.path.basename(path))

    def test_two_reads_give_the_same_records(self):
        again = list(collector.collect(home=self.facts["root"]))
        self.assertEqual(again[1:-1], self.all[1:-1])

    def test_call_ids_match_the_facts(self):
        calls = {(r["tool"], r["id"]) for r in pick(self.all, "call")}
        old = [i for tool, i in calls if tool == "codex" and i.startswith(fx.CODEX_OLD)]
        self.assertEqual({i for tool, i in calls if tool == "claude"}, set(self.facts["claude_calls"]))
        self.assertEqual({i for tool, i in calls if tool == "codex"} - set(old), set(self.facts["codex_calls"]))
        self.assertEqual(len(old), self.facts["codex_old_calls"])


class ClaudeSessionTest(BuiltHome):
    def test_call_keeps_the_largest_usage_and_the_first_time(self):
        call = pick(self.of("session_1"), "call", "msg_0001")
        self.assertEqual(fields(call, "in cr cw cw1h out think stop tools ts"), {
            "in": 10, "cr": 1000, "cw": 0, "cw1h": 500, "out": 80, "think": 30, "stop": "tool_use", "tools": 1,
            "ts": fx.BASE + 5})
        self.assertEqual(fields(call, "model req_model effort thread prompt"), {
            "model": "claude-opus-5-6", "req_model": "opus", "effort": "high", "thread": fx.SESSION_1,
            "prompt": "prompt-0001"})

    def test_speed_and_skill(self):
        call = pick(self.of("session_1"), "call", "msg_0004")
        self.assertEqual(fields(call, "speed skill tools"), {"speed": "fast", "skill": "review", "tools": 2})

    def test_calls_follow_the_nearest_earlier_prompt(self):
        prompts = {r["id"]: r["prompt"] for r in pick(self.of("session_1"), "call")}
        self.assertEqual(prompts, {"msg_0001": "prompt-0001", "msg_0002": "prompt-0001", "msg_0003": "prompt-0001",
                                   "msg_0004": "prompt-0002", "msg_0005": "prompt-0003"})

    def test_human_prompt(self):
        prompt = pick(self.of("session_1"), "prompt", "prompt-0001")
        self.assertEqual(fields(prompt, "origin text chars command flags root ts thread"), {
            "origin": "human", "text": "Fix the parser please", "chars": 21, "command": None,
            "flags": ["workflow_keyword"], "root": None, "ts": fx.BASE, "thread": fx.SESSION_1})

    def test_slash_command(self):
        prompt = pick(self.of("session_1"), "prompt", "prompt-0002")
        self.assertEqual(fields(prompt, "origin text command flags"), {
            "origin": "human", "text": "the last change", "command": "/review", "flags": ["ultra_effort"]})

    def test_notification_behind_a_reminder_line(self):
        prompt = pick(self.of("session_1"), "prompt", "prompt-0003")
        self.assertEqual(fields(prompt, "origin text root"),
                         {"origin": "notification", "text": None, "root": "prompt-0001"})

    def test_agent_spawn_is_merged_with_its_result(self):
        spawn = pick(self.of("session_1"), "spawn", "toolu_agent1")
        self.assertEqual(fields(spawn, SHAPES["spawn"]), {
            "id": "toolu_agent1", "thread": fx.SESSION_1, "call": "msg_0001", "prompt": "prompt-0001",
            "ts": fx.BASE + 6, "kind": "agent", "agent_type": "explorer", "req_model": "sonnet", "req_effort": "low",
            "background": 1, "label": "Look for callers", "run": None, "child": fx.AGENT, "status": "completed"})

    def test_workflow_spawn_and_run(self):
        spawn = pick(self.of("session_1"), "spawn", "toolu_wf1")
        self.assertEqual(fields(spawn, "kind label run child status background"), {
            "kind": "workflow", "label": "review-all", "run": fx.RUN, "child": None, "status": "stopped",
            "background": 1})
        run = pick(self.of("run"), "run", fx.RUN)
        self.assertEqual(fields(run, SHAPES["run"] + " src_ts"), {
            "id": fx.RUN, "thread": fx.SESSION_1, "name": "review-all", "status": "completed", "agents": 1,
            "duration_ms": 4000, "start_ts": fx.BASE + 206, "src_ts": fx.BASE + 206})

    def test_events(self):
        events = {r["type"]: fields(r, "n s prompt") for r in pick(self.of("session_1"), "event")}
        self.assertEqual(events, {
            "tool_error": {"n": None, "s": "Bash", "prompt": "prompt-0001"},
            "compaction": {"n": 150000, "s": "auto", "prompt": "prompt-0001"},
            "skill": {"n": None, "s": "review", "prompt": "prompt-0002"},
            "interrupt": {"n": None, "s": None, "prompt": "prompt-0002"},
            "api_error": {"n": None, "s": "Connection error", "prompt": "prompt-0003"},
            "pr_link": {"n": 7, "s": "https://git.example/alex/proj/pull/7", "prompt": "prompt-0003"},
            "turn_end": {"n": 8000, "s": None, "prompt": "prompt-0003"},
        })

    def test_main_thread_record(self):
        thread = pick(self.of("session_1"), "thread", fx.SESSION_1)
        self.assertEqual(fields(thread, SHAPES["thread"]), {
            "id": fx.SESSION_1, "kind": "main", "parent": None, "spawn": None, "run": None, "agent_type": None,
            "label": None, "phase": None, "cwd": fx.CWD, "branch": "feature-x", "entry": "cli", "version": "9.9.1",
            "title": "Fix the parser", "first_ts": fx.BASE, "last_ts": fx.BASE + 308, "reported_cost": 1.25,
            "stub": 0})

    def test_agent_threads(self):
        agent = pick(self.of("agent"), "thread", fx.AGENT)
        self.assertEqual(fields(agent, "kind parent spawn run agent_type label phase stub"), {
            "kind": "agent", "parent": fx.SESSION_1, "spawn": "toolu_agent1", "run": None,
            "agent_type": "explorer", "label": "Look for callers", "phase": None, "stub": 0})
        worker = pick(self.of("workflow_agent"), "thread", fx.WORKFLOW_AGENT)
        self.assertEqual(fields(worker, "kind parent spawn run phase"), {
            "kind": "workflow_agent", "parent": fx.SESSION_1, "spawn": None, "run": fx.RUN, "phase": "Review"})

    def test_agent_transcript_gives_no_prompt_and_uses_the_parents_prompt_id(self):
        self.assertEqual(pick(self.of("agent"), "prompt"), [])
        call = pick(self.of("agent"), "call", "msg_agent1")
        self.assertEqual(fields(call, "thread prompt cw"), {"thread": fx.AGENT, "prompt": "prompt-0001", "cw": 3000})

    def test_copied_lines_keep_their_session(self):
        copy = self.of("session_2")
        for ident in ("msg_0001", "msg_0002", "msg_0003"):
            self.assertEqual(pick(copy, "call", ident), pick(self.of("session_1"), "call", ident))
        self.assertEqual(pick(copy, "call", "msg_0006")["thread"], fx.SESSION_2)
        self.assertEqual(pick(copy, "prompt", "prompt-0001")["thread"], fx.SESSION_1)
        self.assertEqual({r["id"]: r["stub"] for r in pick(copy, "thread")}, {fx.SESSION_1: 1, fx.SESSION_2: 0})

    def test_a_copy_that_stops_before_the_agent_ended_gives_no_status(self):
        spawn = pick(self.of("session_2"), "spawn", "toolu_agent1")
        self.assertEqual(fields(spawn, "status background child"),
                         {"status": None, "background": 1, "child": fx.AGENT})

    def test_mirror_folder(self):
        def plain(records):
            return [dict(r, mirror=None) for r in records]
        copy = self.of("mirror_session")
        self.assertEqual({r["mirror"] for r in copy}, {fx.MIRROR})
        self.assertEqual(plain(copy), self.of("session_1"))
        agent = pick(self.of("mirror_agent"), "thread", fx.AGENT)
        self.assertEqual(fields(agent, "kind parent spawn agent_type mirror"), {
            "kind": "agent", "parent": fx.SESSION_1, "spawn": "toolu_agent1", "agent_type": None,
            "mirror": fx.MIRROR})
        self.assertEqual(pick(self.of("mirror_run"), "run", fx.RUN)["mirror"], fx.MIRROR)
        self.assertEqual(plain(self.of("mirror_run")), self.of("run"))


class CodexFixtureTest(BuiltHome):
    def test_calls(self):
        call = pick(self.of("codex_main"), "call", "resp_0001")
        self.assertEqual(fields(call, "in cr cw cw1h out think model effort prompt thread"), {
            "in": 400, "cr": 600, "cw": 0, "cw1h": 0, "out": 200, "think": 50, "model": "gpt-6.2-sol",
            "effort": "medium", "prompt": "turn-0001", "thread": fx.CODEX_MAIN})
        later = pick(self.of("codex_main"), "call", "resp_0003")
        self.assertEqual(fields(later, "model effort"), {"model": "gpt-6.2-sol", "effort": "xhigh"})

    def test_prompts(self):
        first = pick(self.of("codex_main"), "prompt", "turn-0001")
        self.assertEqual(fields(first, "origin text chars root ts"), {
            "origin": "human", "text": "Add a flag", "chars": 10, "root": None, "ts": fx.BASE + 2001})
        self.assertEqual(pick(self.of("codex_main"), "prompt", "turn-0004")["origin"], "auto")
        child = pick(self.of("codex_child"), "prompt")
        self.assertEqual([fields(r, "id origin root thread") for r in child], [
            {"id": "turn-0003", "origin": "task", "root": "turn-0001", "thread": fx.CODEX_CHILD}])

    def test_events(self):
        events = {r["type"]: fields(r, "id n s prompt") for r in pick(self.of("codex_main"), "event")}
        self.assertEqual(events, {
            "tool_error": {"id": fx.CODEX_MAIN + ":item-c1", "n": 2, "s": "CommandExecution", "prompt": "turn-0001"},
            "denial": {"id": fx.CODEX_MAIN + ":item-c3", "n": None, "s": "declined", "prompt": "turn-0001"},
            "turn_end": {"id": "turn-0001:end", "n": 10000, "s": None, "prompt": "turn-0001"},
            "compaction": {"id": "%s:%s:compacted" % (fx.CODEX_MAIN, fx.BASE + 2106), "n": None, "s": None,
                           "prompt": "turn-0002"},
            "interrupt": {"id": "turn-0002:aborted", "n": 7000, "s": "interrupted", "prompt": "turn-0002"},
        })

    def test_spawn(self):
        spawn = pick(self.of("codex_main"), "spawn", fx.CODEX_MAIN + ":call_spawn1")
        self.assertEqual(fields(spawn, "kind agent_type req_model req_effort label prompt child"), {
            "kind": "codex_agent", "agent_type": "worker", "req_model": "gpt-6-luna", "req_effort": "low",
            "label": "write_tests", "prompt": "turn-0001", "child": fx.CODEX_CHILD})

    def test_history_of_the_parent_is_not_read_again_from_the_child_file(self):
        child = self.of("codex_child")
        self.assertEqual(pick(child, "spawn"), [])
        self.assertEqual([r["id"] for r in pick(child, "event")], ["turn-0003:end"])

    def test_threads(self):
        main = pick(self.of("codex_main"), "thread", fx.CODEX_MAIN)
        self.assertEqual(fields(main, "kind parent entry version cwd branch"), {
            "kind": "main", "parent": None, "entry": "codex-tui", "version": "9.9.2", "cwd": fx.CWD,
            "branch": "feature-y"})
        self.assertNotIn("0" * 40, json.dumps(self.of("codex_main")))
        child = pick(self.of("codex_child"), "thread", fx.CODEX_CHILD)
        self.assertEqual(fields(child, "kind parent agent_type label"), {
            "kind": "agent", "parent": fx.CODEX_MAIN, "agent_type": "worker", "label": "/root/write_tests"})

    def test_old_format_skips_repeated_totals(self):
        calls = pick(self.of("codex_old"), "call")
        self.assertEqual([fields(r, "id in cr out model effort prompt") for r in calls], [
            {"id": "%s:%s" % (fx.CODEX_OLD, fx.BASE - 4995), "in": 400, "cr": 100, "out": 60, "model": "gpt-6.1-sol",
             "effort": "high", "prompt": "turn-0009"},
            {"id": "%s:%s" % (fx.CODEX_OLD, fx.BASE - 4990), "in": 200, "cr": 500, "out": 20, "model": "gpt-6.1-sol",
             "effort": "high", "prompt": "turn-0009"}])


class ClaudeRulesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.t = fx.Claude(fx.SESSION_1)

    def origins(self):
        return {r["id"]: r["origin"] for r in pick(self.claude(self.t.lines), "prompt")}

    def test_error_messages_are_events_not_calls(self):
        self.t.assistant(1, "msg_1", fx.usage(0, 0), model="<synthetic>")
        self.t.assistant(2, "msg_2", fx.usage(0, 0), model="<synthetic>", isApiErrorMessage=True, error="server_error")
        records = self.claude(self.t.lines)
        self.assertEqual(pick(records, "call"), [])
        self.assertEqual([fields(r, "type s") for r in pick(records, "event")],
                         [{"type": "api_error", "s": "server_error"}])

    def test_cache_writes_without_the_lifetime_split(self):
        use = fx.usage(1, 1, cw5m=70)
        del use["cache_creation"]
        self.t.assistant(1, "msg_1", use)
        self.assertEqual(fields(pick(self.claude(self.t.lines), "call", "msg_1"), "cw cw1h"), {"cw": 70, "cw1h": 0})

    def test_a_zeroed_copy_has_no_tokens_at_all(self):
        use = fx.usage(0, 0, cw1h=900)
        use["cache_creation_input_tokens"] = 0
        self.t.assistant(1, "msg_1", use)
        call = pick(self.claude(self.t.lines), "call", "msg_1")
        self.assertEqual(sum(call[key] for key in ("in", "cr", "cw", "cw1h", "out")), 0)

    def test_a_later_smaller_count_does_not_replace_a_larger_one(self):
        self.t.assistant(1, "msg_1", fx.usage(5, 50))
        self.t.assistant(2, "msg_1", fx.usage(5, 3), stop=None)
        self.assertEqual(fields(pick(self.claude(self.t.lines), "call", "msg_1"), "out stop"),
                         {"out": 50, "stop": "end_turn"})

    def test_a_repeated_tool_block_counts_once(self):
        for at in (1, 2):
            self.t.assistant(at, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Bash")])
        self.t.assistant(3, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_2", "Bash")])
        self.assertEqual(pick(self.claude(self.t.lines), "call", "msg_1")["tools"], 2)

    def test_origin_kinds(self):
        for number, kind in enumerate(("human", "task-notification", "peer", "auto-continuation", "something-new")):
            self.t.user(number, "p-" + kind, "text", kind)
        self.t.user(9, "p-string", "text")["origin"] = "peer"
        self.assertEqual(self.origins(), {
            "p-human": "human", "p-task-notification": "notification", "p-peer": "peer",
            "p-auto-continuation": "auto", "p-something-new": "unknown", "p-string": "peer"})

    def test_machine_text_is_never_human(self):
        expected = {}
        for number, (tag, origin) in enumerate((
                ("task-notification", "notification"), ("scheduled-task", "notification"), ("relay", "notification"),
                ("wake", "auto"), ("side-sessions-event", "notification"), ("ci-monitor-event", "notification"))):
            text = "<%s>x</%s>" % (tag, tag)
            self.t.user(number, "a-" + tag, text, "human")
            self.t.user(number, "b-" + tag, "<system-reminder>r</system-reminder>\n" + text)
            expected.update({"a-" + tag: origin, "b-" + tag: origin})
        self.assertEqual(self.origins(), expected)

    def test_no_origin_key_in_the_file_means_human_unless_meta(self):
        self.t.user(1, "p1", "Do the task")
        self.t.user(2, "p2", "Injected", isMeta=True)
        self.assertEqual(self.origins(), {"p1": "human", "p2": "unknown"})

    def test_no_origin_key_after_lines_with_one_is_unknown(self):
        self.t.user(1, "p1", "Start of a headless run")
        before = self.origins()
        self.t.user(2, "p2", "<task-notification>x</task-notification>", "task-notification")
        self.t.user(3, "p3", "Something injected")
        after = self.origins()
        self.assertEqual(before, {"p1": "human"})
        self.assertEqual(after, {"p1": "human", "p2": "notification", "p3": "unknown"})

    def test_local_command_is_not_a_human_turn(self):
        self.t.user(1, "p1", "<local-command-caveat>c</local-command-caveat>", isMeta=True)
        self.t.user(1, "p1", "<command-name>/model</command-name>\n<command-args></command-args>")
        self.t.user(1, "p1", "<local-command-stdout>set</local-command-stdout>")
        prompt = pick(self.claude(self.t.lines), "prompt", "p1")
        self.assertEqual(fields(prompt, "origin command"), {"origin": "unknown", "command": "/model"})

    def test_a_prompt_takes_its_text_from_the_first_human_line(self):
        self.t.user(1, "p1", "Injected first", isMeta=True)
        self.t.user(2, "p1", "Typed", "human")
        self.t.user(3, "p1", "Typed later", "human")
        prompt = pick(self.claude(self.t.lines), "prompt", "p1")
        self.assertEqual(fields(prompt, "origin text ts"), {"origin": "human", "text": "Typed", "ts": fx.BASE + 2})

    def test_prompt_id_falls_back_to_the_line_uuid(self):
        line = self.t.user(1, None, "Typed", "human")
        self.t.assistant(2, "msg_1", fx.usage(1, 1))
        self.assertEqual(pick(self.claude(self.t.lines), "call", "msg_1")["prompt"], line["uuid"])

    def test_tool_results_summaries_and_interrupts_do_not_change_the_prompt(self):
        self.t.user(1, "p1", "Typed", "human")
        self.t.assistant(2, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Bash")])
        self.t.result(3, "p-other", "toolu_1")
        self.t.user(4, "p-summary", "Summary", isCompactSummary=True)
        self.t.user(5, "p-interrupt", "[Request interrupted by user for tool use]")
        self.t.assistant(6, "msg_2", fx.usage(1, 1))
        records = self.claude(self.t.lines)
        self.assertEqual(pick(records, "call", "msg_2")["prompt"], "p1")
        self.assertEqual([r["id"] for r in pick(records, "prompt")], ["p1"])
        self.assertEqual([r["type"] for r in pick(records, "event")], ["interrupt"])

    def test_a_follow_up_moves_an_agents_later_calls(self):
        t = fx.Claude(fx.SESSION_1, agent="a1")
        t.user(1, "p1", "Start")
        t.assistant(2, "msg_1", fx.usage(1, 1))
        t.user(3, "p2", "Follow-up")
        t.assistant(4, "msg_2", fx.usage(1, 1))
        records = self.claude(t.lines, name=os.path.join(fx.SESSION_1, "subagents", "agent-a1.jsonl"))
        self.assertEqual([r["prompt"] for r in pick(records, "call")], ["p1", "p2"])

    def test_denied_tool_gives_two_events_with_different_ids(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Bash")])
        line = self.t.result(2, "p1", "toolu_1", error=True, toolDenialKind="user-rejected")
        events = pick(self.claude(self.t.lines), "event")
        self.assertEqual({(r["id"], r["type"], r["s"]) for r in events}, {
            (line["uuid"] + ":toolu_1", "tool_error", "Bash"),
            (line["uuid"] + ":denial", "denial", "user-rejected")})

    def test_background_from_the_input_and_from_the_result(self):
        def spawn(ident, status, **given):
            self.t.assistant(1, "msg_" + ident, fx.usage(1, 1), content=[fx.tool_use(ident, "Agent", **given)])
            if status:
                self.t.result(2, "p1", ident, toolUseResult={"status": status, "agentId": "a1"})
        spawn("t1", "completed", run_in_background="true")
        spawn("t2", "completed", run_in_background=False)
        spawn("t3", "completed")
        spawn("t4", "async_launched")
        spawn("t5", None)
        found = {r["id"]: r["background"] for r in pick(self.claude(self.t.lines), "spawn")}
        self.assertEqual(found, {"t1": 1, "t2": 0, "t3": 0, "t4": 1, "t5": None})

    def end_of(self, *texts, **attachment):
        """The status of a background agent after these user texts, or after one attachment."""
        self.t.lines = []
        self.t.assistant(1, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Agent")])
        self.t.result(2, "p1", "toolu_1", toolUseResult={"status": "async_launched", "agentId": "a1"})
        for number, text in enumerate(texts):
            self.t.user(3 + number, "p%d" % number, text, "task-notification")
        if attachment:
            self.t.add("attachment", 9, attachment=attachment)
        return pick(self.claude(self.t.lines), "spawn", "toolu_1")["status"]

    def test_the_end_of_a_background_agent(self):
        note = fx.notification
        self.assertEqual(self.end_of(), "async_launched")
        self.assertEqual(self.end_of(note("a1", "failed", "toolu_1")), "failed")
        self.assertEqual(self.end_of("<system-reminder>r</system-reminder>\n" + note("a1", "killed")), "killed")
        self.assertEqual(self.end_of(note("a1", "failed", "toolu_1"), note("a1", "completed", "toolu_message")),
                         "completed")
        self.assertEqual(self.end_of(type="queued_command", prompt=note("a1", "completed")), "completed")
        self.assertEqual(self.end_of(type="task_status", taskId="a1", status="completed"), "completed")

    def test_what_does_not_end_a_background_agent(self):
        note = fx.notification
        inner = "<status>failed</status><tool-use-id>toolu_1</tool-use-id>"
        for text in (note("a2", "completed", "toolu_2"), note("a1", None, "toolu_1", result=inner),
                     "Look at this: " + note("a1", "completed", "toolu_1")):
            self.assertEqual(self.end_of(text), "async_launched")
        self.assertEqual(self.end_of(type="task_status", taskId="a1", status="running"), "async_launched")

    def test_folder_and_branch_come_from_the_most_lines(self):
        def facts(*pairs):
            self.t.lines = []
            for number, (cwd, branch) in enumerate(pairs):
                self.t.user(number, "p%d" % number, "Typed", "human").update(cwd=cwd, gitBranch=branch)
            return tuple(fields(pick(self.claude(self.t.lines), "thread", fx.SESSION_1), "cwd branch").values())
        self.assertEqual(facts(("/a", "main"), ("/a", "fix"), ("/b", "fix"), ("/a", "main"), ("/a", "fix")),
                         ("/a", "fix"))
        self.assertEqual(facts(("/a", "fix"), ("/a", "fix"), ("/b", "main")), ("/a", "fix"))
        self.assertEqual(facts(("/a", "main"), ("/b", "fix")), ("/b", "fix"))
        self.assertEqual(facts(("/b", "fix"), ("/a", "main"), ("/b", None)), ("/b", "main"))

    def test_title_without_a_custom_one_and_from_another_session(self):
        self.t.bare("ai-title", aiTitle="Generated")
        self.t.bare("custom-title", customTitle="Of the copied session")["sessionId"] = fx.SESSION_2
        self.assertEqual(pick(self.claude(self.t.lines), "thread", fx.SESSION_1)["title"], "Generated")

    def test_thread_facts_come_from_the_files_own_lines(self):
        self.t.user(1, "p1", "Copied", "human").update(sessionId=fx.SESSION_2, cwd="/home/alex/other")
        self.t.bare("cost-state", totalCostUSD=2.0)
        self.t.bare("cost-state", totalCostUSD=9.0)["sessionId"] = fx.SESSION_2
        self.t.user(2, "p2", "Own", "human", turnPromptId="p2")
        records = self.claude(self.t.lines)
        self.assertEqual(fields(pick(records, "thread", fx.SESSION_1), "cwd reported_cost"),
                         {"cwd": fx.CWD, "reported_cost": 2.0})
        self.assertIsNone(pick(records, "prompt", "p2")["root"])

    def test_repeated_pr_link_is_one_event(self):
        for _ in range(2):
            self.t.bare("pr-link", prNumber=7, prRepository="alex/proj", prUrl="u", timestamp=fx.iso(fx.BASE))
        self.assertEqual(len(pick(self.claude(self.t.lines), "event")), 1)

    def test_iterations_add_no_tokens(self):
        self.t.assistant(1, "msg_1", fx.usage(5, 50, cr=7, iterations=[
            {"type": "message", "input_tokens": 5, "output_tokens": 20, "cache_read_input_tokens": 7},
            {"type": "message", "input_tokens": 5, "output_tokens": 30, "cache_read_input_tokens": 7}]))
        self.assertEqual(fields(pick(self.claude(self.t.lines), "call", "msg_1"), "in cr cw cw1h out think"),
                         {"in": 5, "cr": 7, "cw": 0, "cw1h": 0, "out": 50, "think": 0})

    def test_the_older_tool_name_task_gives_a_spawn(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Task", description="Look")])
        spawn = pick(self.claude(self.t.lines), "spawn", "toolu_1")
        self.assertEqual(fields(spawn, "kind label"), {"kind": "agent", "label": "Look"})

    def test_a_failed_spawn_without_a_status_is_an_error(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Agent")])
        self.t.result(2, "p1", "toolu_1", error=True, toolUseResult="Error: no such agent type")
        self.assertEqual(pick(self.claude(self.t.lines), "spawn", "toolu_1")["status"], "error")

    def test_workflow_label_from_the_name_in_the_input(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1), content=[fx.tool_use("toolu_1", "Workflow", name="check-links")])
        self.assertEqual(pick(self.claude(self.t.lines), "spawn", "toolu_1")["label"], "check-links")

    def test_skill_from_the_attribution_object(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1), attribution={"Skill": "review"})
        self.assertEqual(pick(self.claude(self.t.lines), "call", "msg_1")["skill"], "review")

    def test_a_cancel_without_the_marker_text_is_an_interrupt(self):
        self.t.user(1, "p1", "Typed", "human")
        self.t.user(2, "p2", "Other text", interruptedByCancel=True)
        records = self.claude(self.t.lines)
        self.assertEqual([r["type"] for r in pick(records, "event")], ["interrupt"])
        self.assertEqual([r["id"] for r in pick(records, "prompt")], ["p1"])

    def test_shell_input_is_unwrapped(self):
        self.t.user(1, "p1", "<bash-input>make test</bash-input>", "human")
        self.assertEqual(fields(pick(self.claude(self.t.lines), "prompt", "p1"), "text chars command"),
                         {"text": "make test", "chars": 9, "command": None})

    def test_flat_workflow_agent_in_a_mirror_folder(self):
        t = fx.Claude(fx.SESSION_1, agent="a1")
        t.assistant(2, "msg_1", fx.usage(1, 1))
        records = self.claude(t.lines, name="workflow-agent-a1.jsonl", project=fx.MIRROR)
        self.assertEqual(fields(pick(records, "thread", "a1"), "kind parent run"),
                         {"kind": "workflow_agent", "parent": fx.SESSION_1, "run": None})

    def test_json_with_spaces_is_read_by_the_second_pass(self):
        self.t.assistant(1, "msg_1", fx.usage(1, 1))
        lines = [json.dumps(line).encode("utf-8") for line in self.t.lines]
        records = self.claude(lines)
        self.assertEqual(len(pick(records, "call")), 1)
        self.assertEqual(pick(records, "file")[0]["lines"], 1)

    def test_the_raw_line_test_changes_no_record(self):
        lines = fx._session_1()
        fast = self.claude(lines)
        with mock.patch.object(collector._ClaudeParser, "WANTED", None):
            slow = self.records()
        self.assertGreater(len(fast), 10)
        self.assertEqual(fast[1:-1], slow[1:-1])


class CodexRulesTest(TempHome):
    def setUp(self):
        super().setUp()
        self.c = fx.Codex(fx.CODEX_MAIN)

    def thread(self, **meta):
        self.c.lines = []
        self.c.meta(0, **meta)
        return pick(self.codex(self.c.lines), "thread", fx.CODEX_MAIN)

    def test_thread_kinds(self):
        self.assertEqual(self.thread(source="exec")["kind"], "main")
        self.assertEqual(self.thread(source={"subagent": {"other": "guardian"}}, thread_source=None)["kind"],
                         "guardian")
        self.assertEqual(self.thread(source={"subagent": "guardian"}, thread_source=None)["kind"], "guardian")
        self.assertEqual(self.thread(thread_source="guardian_review", parent_thread_id="t0")["kind"], "guardian")
        agent = self.thread(thread_source=None, source={"subagent": {"thread_spawn": {
            "parent_thread_id": "t0", "agent_role": "worker", "agent_path": "/root/x"}}})
        self.assertEqual(fields(agent, "kind parent agent_type label"),
                         {"kind": "agent", "parent": "t0", "agent_type": "worker", "label": "/root/x"})

    def test_thread_settings_set_model_and_effort(self):
        self.c.meta(0)
        self.c.add("turn_context", 1, turn_id="t1", model="gpt-6.1-sol", effort="low")
        self.c.event("thread_settings_applied", 2,
                     thread_settings={"model": "gpt-6-luna", "reasoning_effort": "ultra"})
        self.c.usage(3, "r1", "t1", 10, 5)
        self.assertEqual(fields(pick(self.codex(self.c.lines), "call", "r1"), "model effort"),
                         {"model": "gpt-6-luna", "effort": "ultra"})

    def test_configuration_update_sets_the_model(self):
        self.c.meta(0)
        self.c.add("turn_context", 1, turn_id="t1", model="gpt-6.1-sol", effort="low")
        self.c.add("response_item", 2, type="configuration_update", model="gpt-6-luna")
        self.c.usage(3, "r1", "t1", 10, 5)
        self.assertEqual(fields(pick(self.codex(self.c.lines), "call", "r1"), "model effort"),
                         {"model": "gpt-6-luna", "effort": "low"})

    def test_cache_writes_are_part_of_the_input(self):
        self.c.meta(0)
        self.c.usage(1, "r1", "t1", 100, 5, cached=60, written=30)
        self.c.usage(2, "r2", "t1", 10, 5, cached=60)
        records = self.codex(self.c.lines)
        self.assertEqual(fields(pick(records, "call", "r1"), "in cr cw"), {"in": 10, "cr": 60, "cw": 30})
        self.assertEqual(pick(records, "call", "r2")["in"], 0)

    def test_usage_records_replace_token_counts(self):
        self.c.meta(0)
        self.c.event("token_count", 1, info={"last_token_usage": {"input_tokens": 10}, "total_token_usage": {}})
        self.c.usage(1, "r1", "t1", 10, 5)
        self.assertEqual([r["id"] for r in pick(self.codex(self.c.lines), "call")], ["r1"])

    def old_count(self, at, total):
        self.c.event("token_count", at, info={"last_token_usage": {"input_tokens": 10, "output_tokens": 5},
                                              "total_token_usage": {"total_tokens": total}})

    def test_one_usage_record_is_enough_to_leave_out_every_token_count(self):
        # The count before the first record can repeat the totals of the file that the thread continues.
        self.c.meta(0)
        self.old_count(1, 15)
        self.old_count(2, 30)
        old = [r["id"] for r in pick(self.codex(self.c.lines), "call")]
        self.c.usage(3, "r1", "t1", 10, 5)
        self.assertEqual(old, ["%s:%s" % (fx.CODEX_MAIN, fx.BASE + at) for at in (1, 2)])
        self.assertEqual([r["id"] for r in pick(self.codex(self.c.lines), "call")], ["r1"])

    def test_two_token_counts_with_one_timestamp_are_two_calls(self):
        self.c.meta(0)
        self.old_count(1, 15)
        self.old_count(1, 30)
        first = "%s:%s" % (fx.CODEX_MAIN, fx.BASE + 1)
        self.assertEqual([r["id"] for r in pick(self.codex(self.c.lines), "call")], [first, first + ":30"])

    def test_failed_tools(self):
        self.c.meta(0)
        self.c.item(1, "t1", type="CommandExecution", id="i1", status="failed", exit_code=None)
        self.c.item(1, "t1", type="CommandExecution", id="i2", status="completed", exit_code=1)
        self.c.item(1, "t1", type="McpToolCall", id="i3", status="failed", tool="search")
        self.c.item(1, "t1", type="DynamicToolCall", id="i4", status="completed", tool="lookup", error={"m": "x"})
        self.c.item(1, "t1", type="McpToolCall", id="i5", status="completed", tool="search", error=None)
        events = pick(self.codex(self.c.lines), "event")
        self.assertEqual([(r["id"].split(":")[1], r["s"], r["n"]) for r in events], [
            ("i1", "CommandExecution", None), ("i2", "CommandExecution", 1), ("i3", "search", None),
            ("i4", "lookup", None)])

    def test_a_refused_item_is_a_denial_and_not_an_error(self):
        self.c.meta(0)
        self.c.item(1, "t1", type="CommandExecution", id="i1", status="declined", exit_code=1)
        self.c.item(1, "t1", type="FileChange", id="i2", status="declined")
        self.c.item(1, "t1", type="FileChange", id="i3", status="completed")
        self.c.item(1, "t1", type="McpToolCall", id="i4", status="denied", tool="search", error={"m": "x"})
        self.c.item(1, "t1", type="FileChange", id="i5", status="rejected")
        events = pick(self.codex(self.c.lines), "event")
        self.assertEqual([(r["id"].split(":")[1], r["type"], r["s"]) for r in events],
                         [("i1", "denial", "declined"), ("i2", "denial", "declined"), ("i4", "denial", "denied"),
                          ("i5", "denial", "rejected")])

    def test_origin_of_a_turn_without_a_user_message(self):
        def origins(**meta):
            self.c.lines = []
            self.c.meta(0, **meta)
            for number, turn in enumerate(("t1", "t2", "t3")):
                self.c.event("task_started", number, turn_id=turn)
                if turn == "t1":
                    self.c.item(number, turn, type="UserMessage", id="i1", content=[{"type": "image"}])
                elif turn == "t2":
                    self.c.event("user_message", number, message="Typed")
            return [r["origin"] for r in pick(self.codex(self.c.lines), "prompt")]
        self.assertEqual(origins(), ["human", "human", "auto"])
        self.assertEqual(origins(thread_source="subagent"), ["task"] * 3)

    def test_an_agent_thread_stores_no_prompt_text(self):
        self.c.meta(0, thread_source="subagent")
        self.c.event("task_started", 1, turn_id="t1")
        self.c.item(2, "t1", type="UserMessage", id="i1", content=[{"type": "text", "text": "Write tests"}])
        self.assertEqual(fields(pick(self.codex(self.c.lines), "prompt", "t1"), "text chars"),
                         {"text": None, "chars": 11})

    def test_child_only_from_an_item_with_the_id_of_the_spawn_call(self):
        self.c.meta(0)
        self.c.spawn(1, "call_1", task_name="a")
        self.c.item(2, "t1", type="SubAgentActivity", id="call_other", kind="interacted", agent_thread_id="thread-x")
        self.assertIsNone(pick(self.codex(self.c.lines), "spawn")[0]["child"])

    def test_turn_error_kind(self):
        self.c.meta(0)
        self.c.event("task_complete", 1, turn_id="t1", duration_ms=5, error={"type": "usage_limit", "message": "m"})
        self.assertEqual(pick(self.codex(self.c.lines), "event", "t1:end")["s"], "usage_limit")

    def test_history_repeated_in_a_resumed_file_gives_the_same_ids(self):
        lines = fx._codex_main()
        moved = [dict(line, ordinal=line["ordinal"] + 50) for line in lines[1:]]
        ids = [{(r["k"], r["id"]) for r in self.codex(version) if "id" in r}
               for version in (lines, [lines[0]] + moved)]
        self.assertGreater(len(ids[0]), 10)
        self.assertEqual(ids[0], ids[1])

    def test_thread_id_from_the_file_name_when_the_first_line_is_lost(self):
        self.c.usage(1, "r1", "t1", 10, 5, thread_id=None)
        records = self.codex([b"{broken"] + self.c.lines)
        self.assertEqual(pick(records, "call", "r1")["thread"], fx.CODEX_MAIN)
        self.assertEqual(pick(records, "file")[0]["bad_lines"], 1)


class AntigravityTest(BuiltHome):
    def of_log(self, kind):
        return pick(self.of("antigravity"), kind)

    def test_each_step_once_with_the_largest_counts(self):
        self.assertEqual([r["id"] for r in pick(self.all, "call") if r["tool"] == "antigravity"],
                         self.facts["antigravity_calls"] + self.facts["antigravity_parent_calls"]
                         + self.facts["antigravity_agent_calls"])
        self.assertEqual([fields(r, "in cr cw cw1h out think tools ts") for r in self.of_log("call")], [
            {"in": 900, "cr": 0, "cw": 0, "cw1h": 0, "out": 60, "think": 0, "tools": 2, "ts": fx.BASE + 4003},
            {"in": 100, "cr": 950, "cw": 0, "cw1h": 0, "out": 40, "think": 0, "tools": 0, "ts": fx.BASE + 4008},
            {"in": 120, "cr": 1100, "cw": 0, "cw1h": 0, "out": 30, "think": 0, "tools": 0, "ts": fx.BASE + 4102}])

    def test_effort_leaves_the_model_name(self):
        self.assertEqual([(r["model"], r["effort"]) for r in self.of_log("call")], [
            ("gemini-4-neon", "high"), ("claude-opus-5-5", "medium"), ("gemini-4-neon", None)])

    def test_prompts_and_the_calls_that_follow_them(self):
        first, second = ("%s:%d" % (fx.CONVERSATION, step) for step in (0, 7))
        self.assertEqual([fields(r, SHAPES["prompt"]) for r in self.of_log("prompt")], [
            {"id": first, "thread": fx.CONVERSATION, "ts": fx.BASE + 4000, "origin": "human", "root": None,
             "text": "Draw a chart", "chars": 12, "command": None, "flags": []},
            {"id": second, "thread": fx.CONVERSATION, "ts": fx.BASE + 4100, "origin": "human", "root": None,
             "text": "Make it blue", "chars": 12, "command": None, "flags": []}])
        self.assertEqual([r["prompt"] for r in self.of_log("call")], [first, first, second])

    def test_thread_and_events(self):
        thread, = self.of_log("thread")
        self.assertEqual({key: value for key, value in thread.items() if value is not None}, {
            "k": "thread", "tool": "antigravity", "id": fx.CONVERSATION, "kind": "main", "entry": "antigravity",
            "first_ts": fx.BASE + 4000, "last_ts": fx.BASE + 4102, "stub": 0, "src_ts": fx.BASE + 4000})
        event, = self.of_log("event")
        self.assertEqual(fields(event, "id thread type prompt n s ts"), {
            "id": fx.CONVERSATION + ":3", "thread": fx.CONVERSATION, "type": "tool_error",
            "prompt": fx.CONVERSATION + ":0", "n": None, "s": None, "ts": fx.BASE + 4005})

    def test_one_file_is_read_per_conversation(self):
        files = [r for r in pick(self.all, "file") if r["tool"] == "antigravity"]
        self.assertEqual([fields(r, "path bad_lines skipped") for r in files], [
            {"path": self.facts["paths"][name], "bad_lines": 0, "skipped": None}
            for name in ("antigravity", "antigravity_parent", "antigravity_agent")])

    def test_a_conversation_without_agents_has_no_spawn(self):
        self.assertEqual(self.of_log("spawn"), [])

    def test_each_agent_call_is_a_spawn(self):
        call = {"thread": fx.AGENTS_CONVERSATION, "call": fx.AGENTS_CONVERSATION + ":1",
                "prompt": fx.AGENTS_CONVERSATION + ":0", "ts": fx.BASE + 5002, "kind": "antigravity_agent",
                "agent_type": "research", "req_effort": None, "background": None, "run": None, "status": None}
        first, second = self.facts["antigravity_spawns"]
        self.assertEqual([fields(r, SHAPES["spawn"]) for r in pick(self.of("antigravity_parent"), "spawn")], [
            dict(call, id=first, label="Old parser reader", req_model="flash", child=fx.AGENT_CONVERSATION),
            dict(call, id=second, label="New parser reader", req_model=None, child=fx.AGENT_WITHOUT_LOG)])

    def test_the_conversation_that_starts_agents_stays_main(self):
        records = self.of("antigravity_parent")
        self.assertEqual([fields(r, "id kind parent") for r in pick(records, "thread")],
                         [{"id": fx.AGENTS_CONVERSATION, "kind": "main", "parent": None}])
        self.assertEqual([(r["id"], r["tools"]) for r in pick(records, "call")],
                         list(zip(self.facts["antigravity_parent_calls"], (3, 0))))

    def test_the_conversation_of_an_agent(self):
        records = self.of("antigravity_agent")
        thread, = pick(records, "thread")
        self.assertEqual({key: value for key, value in thread.items() if value is not None}, {
            "k": "thread", "tool": "antigravity", "id": fx.AGENT_CONVERSATION, "kind": "agent",
            "parent": fx.AGENTS_CONVERSATION, "entry": "antigravity", "first_ts": fx.BASE + 5005,
            "last_ts": fx.BASE + 5020, "stub": 0, "src_ts": fx.BASE + 5005})
        self.assertEqual([(r["id"], r["prompt"]) for r in pick(records, "call")],
                         [(ident, None) for ident in self.facts["antigravity_agent_calls"]])
        self.assertEqual({r["k"] for r in records}, {"thread", "call"})

    def test_the_task_text_of_an_agent_is_not_in_the_records(self):
        with open(self.facts["paths"]["antigravity_parent"], encoding="utf-8") as handle:
            self.assertIn("invented-task-text", handle.read())
        self.assertNotIn("invented-task-text", json.dumps(self.all))


class AntigravityFilesTest(TempHome):
    def log(self, name, lines, root="antigravity-cli", conversation="c1"):
        return fx.write_lines(os.path.join(self.home, ".gemini", root, "brain", conversation, ".system_generated",
                                           "logs", name), lines)

    def test_the_short_log_is_read_when_the_full_one_is_missing(self):
        self.log("transcript.jsonl", fx._conversation())
        records = self.records()
        self.assertEqual(len(pick(records, "call")), 3)
        self.assertEqual(pick(records, "thread", "c1")["entry"], "antigravity-cli")

    def of_steps(self, kind, steps):
        self.log("transcript_full.jsonl", steps.lines)
        return pick(self.records(), kind)

    def test_a_later_smaller_copy_of_a_step_does_not_replace_the_larger_one(self):
        a = fx.Antigravity()
        a.model(1, 1, 900, 0, 60)
        a.model(1, 2, 900, 0, 5)
        self.assertEqual([r["out"] for r in self.of_steps("call", a)], [60])

    def test_only_input_from_the_user_is_a_prompt(self):
        a = fx.Antigravity()
        a.add(0, 1, "USER_INPUT", "SYSTEM", content="Injected")
        a.user(1, 2, "Typed")
        self.assertEqual([r["text"] for r in self.of_steps("prompt", a)], ["Typed"])

    def test_prompt_text_without_the_wrapper_is_used_as_it_is(self):
        a = fx.Antigravity()
        a.add(0, 1, "USER_INPUT", "USER_EXPLICIT", content="Plain words")
        self.assertEqual([fields(r, "text chars") for r in self.of_steps("prompt", a)],
                         [{"text": "Plain words", "chars": 11}])

    def test_every_effort_ending(self):
        endings = ["minimal", "low", "medium", "high", "xhigh", "max"]
        a = fx.Antigravity()
        for step, ending in enumerate(endings):
            a.model(step, step, 1, 0, 1, model="gemini-4-neon-" + ending)
        self.assertEqual([(r["model"], r["effort"]) for r in self.of_steps("call", a)],
                         [("gemini-4-neon", ending) for ending in endings])

    def test_no_other_file_under_the_folder_is_opened(self):
        facts = fx.build_home(self.home)
        opened = []

        def spy(path, *args, **options):
            opened.append(str(path))
            return io.open(path, *args, **options)
        with mock.patch.object(collector, "open", spy, create=True):
            self.records()
        self.assertEqual([path for path in opened if "/.gemini/" in path], [
            facts["paths"][name] for name in ("antigravity", "antigravity_parent", "antigravity_agent")])

    def test_wrong_value_types_do_not_raise(self):
        lines = []
        for value in (None, 5, "x", [], {}, True, -1, 1.5, float("inf")):
            for kind, source in (("PLANNER_RESPONSE", "MODEL"), ("USER_INPUT", "USER_EXPLICIT"), ("GENERIC", "MODEL")):
                for name in ("step_index", "created_at", "model", "input_tokens", "tool_calls", "content", "status",
                             "type", "source"):
                    lines.append(dict({"type": kind, "source": source, "step_index": len(lines)}, **{name: value}))
        self.log("transcript_full.jsonl", lines)
        records = self.records()
        self.assertIsNone(pick(records, "file")[0]["skipped"])
        json.dumps(records, allow_nan=False)


class AntigravityAgentsTest(TempHome):
    A, B, C = ("aaaaaaaa-0000-4000-8000-00000000000%d" % n for n in (1, 2, 3))

    def setUp(self):
        super().setUp()
        self.a = fx.Antigravity()

    def read(self, **options):
        fx.write_lines(fx._conversation_log(self.home, "c1"), self.a.lines)
        records = self.records(**options)
        self.assertIsNone(pick(records, "file")[0]["skipped"])
        return records

    def invoke(self, step, *names, **fields):
        """A model step that starts one agent per name."""
        return self.a.model(step, step, 10, 0, 5, tool_calls=[fx.invoke_agent(Role=name) for name in names], **fields)

    def children(self, **options):
        return {r["label"]: r["child"] for r in pick(self.read(**options), "spawn")}

    def kind(self):
        thread = pick(self.read(), "thread", "c1")
        return thread["kind"], thread["parent"]

    def test_a_call_with_no_created_step_yet_has_no_child(self):
        self.invoke(1, "one", "two")
        self.a.created(2, 2, self.A)
        self.assertEqual(self.children(), {"one": self.A, "two": None})

    def test_a_created_step_that_is_not_done_names_no_child(self):
        self.invoke(1, "one")
        self.a.created(2, 2, self.A)["status"] = "RUNNING"
        self.assertEqual(self.children(), {"one": None})

    def test_agents_of_several_steps(self):
        self.a.user(0, 0, "First")
        self.invoke(1, "one", "two")
        self.a.created(2, 2, self.A)
        self.a.created(3, 3, self.B)
        self.a.user(4, 4, "Second")
        self.invoke(5, "three")
        self.a.created(6, 6, self.C)
        self.assertEqual([fields(r, "id prompt child") for r in pick(self.read(), "spawn")], [
            {"id": "c1:1:0", "prompt": "c1:0", "child": self.A}, {"id": "c1:1:1", "prompt": "c1:0", "child": self.B},
            {"id": "c1:5:0", "prompt": "c1:4", "child": self.C}])

    def test_steps_pair_in_step_order_whatever_their_order_in_the_file(self):
        self.a.created(3, 3, self.B)
        self.a.created(2, 2, self.A)
        self.invoke(1, "one", "two")
        self.assertEqual(self.children(), {"one": self.A, "two": self.B})

    def test_words_that_a_tool_result_only_quotes_use_up_no_call(self):
        words = "Created the following subagent:"
        for content in (words, "docs/notes.md:3: the line '%s' names the child" % words,
                        '_CREATED = r"%s"\n{"conversationId": "%s"}' % (words, self.C),
                        'see: %s\n{"conversationId": "%s"}' % (words, self.C)):
            with self.subTest(content=content):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two")
                self.a.add(2, 2, "GENERIC", "MODEL", content=content)
                self.a.created(3, 3, self.A)
                self.a.created(4, 4, self.B)
                self.assertEqual(self.children(), {"one": self.A, "two": self.B})

    def test_a_conversation_that_names_itself_as_sender_is_main(self):
        self.a.message(0, 0, self.A)
        self.a.model(1, 1, 10, 0, 5)
        fx.write_lines(fx._conversation_log(self.home, self.A), self.a.lines)
        thread = pick(self.records(), "thread", self.A)
        self.assertEqual((thread["kind"], thread["parent"]), ("main", None))

    def test_a_created_step_with_no_readable_id_leaves_its_own_call_without_a_child(self):
        words = "Created the following subagent:"
        for content in (words + "\n{", words + '\n{"conversationId": "aaaaaaaa-0000',
                        words + '\n{"conversationId": 5}', words + '\n{"conversationId": "../../c9"}',
                        words + '\n{"conversationId": "%s0"}' % self.C, words + '\n{} "conversationId": "%s"' % self.C):
            with self.subTest(content=content):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two")
                self.a.add(2, 2, "GENERIC", "MODEL", content=content)
                self.a.created(3, 3, self.B)
                self.assertEqual(self.children(), {"one": None, "two": self.B})

    def test_a_created_step_before_any_call_is_not_used(self):
        self.a.created(0, 0, self.A)
        self.invoke(1, "one")
        self.a.created(2, 2, self.B)
        self.a.created(3, 3, self.C)
        self.assertEqual(self.children(), {"one": self.B})

    def test_a_failed_call_does_not_take_the_agent_of_the_next_one(self):
        self.invoke(1, "one", "two")
        self.a.add(2, 2, "GENERIC", "MODEL", "ERROR", content="")
        self.a.created(3, 3, self.A)
        self.invoke(4, "three")
        self.a.add(5, 5, "GENERIC", "MODEL", "ERROR", content="")
        self.invoke(6, "four")
        self.a.created(7, 7, self.B)
        self.assertEqual(self.children(), {"one": None, "two": self.A, "three": None, "four": self.B})

    def test_an_error_that_can_be_of_another_tool_closes_no_call(self):
        self.invoke(1, "one")["tool_calls"].append({"name": "view_file", "args": {}})
        self.a.add(2, 2, "GENERIC", "MODEL", "ERROR", content="")
        self.a.created(3, 3, self.A)
        self.assertEqual(self.children(), {"one": self.A})

    def test_repeated_steps_count_once(self):
        self.invoke(1, "one", "two")
        self.invoke(1, "one", "two")["output_tokens"] = 50
        self.a.created(2, 2, self.A)
        self.a.created(2, 2, self.A)
        self.a.created(3, 3, self.A)
        self.a.created(4, 4, self.B)
        self.assertEqual([(r["id"], r["child"]) for r in pick(self.read(), "spawn")],
                         [("c1:1:0", self.A), ("c1:1:1", self.B)])

    def test_content_in_parts(self):
        self.invoke(1, "one")
        for line in (self.a.message(0, 0, self.B), self.a.created(2, 2, self.A)):
            line["content"] = [{"type": "text", "text": line["content"]}]
        self.assertEqual(self.children(), {"one": self.A})
        self.assertEqual(self.kind(), ("agent", self.B))

    def test_values_that_are_not_text_give_null(self):
        self.a.model(1, 1, 10, 0, 5, tool_calls=[
            fx.invoke_agent(TypeName=5, Role=["x"], Model={}), {"name": "invoke_subagent", "args": "x"},
            {"name": "invoke_subagent"}, "invoke_subagent", None, {"name": ["invoke_subagent"]}])
        self.assertEqual([fields(r, "id agent_type label req_model child") for r in pick(self.read(), "spawn")], [
            {"id": "c1:1:%d" % n, "agent_type": None, "label": None, "req_model": None, "child": None}
            for n in range(3)])

    def test_words_of_a_spawn_are_masked_and_cut(self):
        secret = "sk-" + "a1" * 10
        self.a.model(1, 1, 10, 0, 5, tool_calls=[fx.invoke_agent(
            TypeName=secret, Role="Use %s now %s" % (secret, "x" * 300), Model=secret)])
        spawn, = pick(self.read(), "spawn")
        self.assertEqual((spawn["agent_type"], spawn["req_model"]), ("[masked]", "[masked]"))
        self.assertTrue(spawn["label"].startswith("Use [masked] now xxx"))
        self.assertEqual(len(spawn["label"]), collector.PREVIEW_CHARS)

    def test_no_prompt_and_no_message_from_a_conversation_is_main(self):
        first_steps = {
            "no system step": lambda: None,
            "no sender": lambda: self.a.add(0, 0, "SYSTEM_MESSAGE", "SYSTEM", content="text"),
            "sender is no conversation": lambda: self.a.message(0, 0, "scheduler", "sender=" + self.A),
            "another source": lambda: self.a.message(0, 0, self.A).update(source="MODEL"),
            "message is not first": lambda: (self.a.add(0, 0, "NEW_KIND", "SYSTEM"), self.a.message(1, 1, self.A)),
            "message is first in the file only": lambda: (
                self.a.message(1, 1, self.A), self.a.add(0, 0, "NEW_KIND", "SYSTEM")),
        }
        for name, add in first_steps.items():
            with self.subTest(name):
                self.a = fx.Antigravity()
                add()
                self.a.model(2, 2, 10, 0, 5)
                self.assertEqual(self.kind(), ("main", None))

    def test_a_repeated_first_step_can_name_the_sender_in_any_copy(self):
        for senders in ((self.A, ""), ("", self.A)):
            with self.subTest(senders):
                self.a = fx.Antigravity()
                for sender in senders:
                    self.a.message(0, 0, sender)
                self.a.model(1, 1, 10, 0, 5)
                self.assertEqual(self.kind(), ("agent", self.A))

    def test_a_person_typed_in_a_conversation_that_began_with_a_message(self):
        self.a.message(0, 0, self.A)
        self.a.model(1, 1, 10, 0, 5)
        self.assertEqual(self.kind(), ("agent", self.A))
        self.a.user(2, 2, "Go on")
        self.assertEqual(self.kind(), ("main", None))

    def test_labels_stay_without_text_as_for_codex(self):
        fx.build_home(self.home)
        kept = {(r["tool"], r["agent_type"], r["label"]) for r in pick(self.records(store_text=False), "spawn")}
        self.assertLessEqual({("codex", "worker", "write_tests"), ("antigravity", "research", "New parser reader")},
                             kept)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            collector.main(["--home", self.home, "--tools", "antigravity", "--no-text"])
        spawns = pick([json.loads(line) for line in out.getvalue().splitlines()], "spawn")
        self.assertEqual([(r["agent_type"], r["label"]) for r in spawns],
                         [("research", "Old parser reader"), ("research", "New parser reader")])

    def test_batched_subagents_in_one_tool_call(self):
        self.a.model(1, 1, 10, 0, 5, tool_calls=[{
            "name": "invoke_subagent",
            "args": {
                "Subagents": [
                    {"TypeName": "research", "Role": "First reader", "Model": "flash", "Prompt": "secret"},
                    {"TypeName": "self", "Role": "Second reader", "Model": "inherit"},
                ],
                "toolSummary": "Run two",
            },
        }])
        self.a.created(2, 2, self.A)
        self.a.created(3, 3, self.B)
        spawns = pick(self.read(), "spawn")
        self.assertEqual([fields(r, "id agent_type label req_model child") for r in spawns], [
            {"id": "c1:1:0", "agent_type": "research", "label": "First reader", "req_model": "flash", "child": self.A},
            {"id": "c1:1:1", "agent_type": "self", "label": "Second reader", "req_model": "inherit", "child": self.B},
        ])

    def test_several_created_agents_in_one_tool_result(self):
        repeated = ("Created the following subagent:\n%s\nCreated the following subagent:\n%s" % (
            json.dumps({"conversationId": self.A}), json.dumps({"conversationId": self.B})))
        listed = ("Created the following subagents:\n" + json.dumps([
            {"conversationId": self.A}, {"conversationId": self.B}]))
        bad_first = ("Created the following subagents:\n" + json.dumps([
            {"conversationId": "not-a-uuid"}, {"conversationId": self.B}]))
        bad_repeated = ("Created the following subagent:\n{\"conversationId\": 5}\n"
                        "Created the following subagent:\n" + json.dumps({"conversationId": self.B}))
        for name, content, expected in (
            ("repeated blocks", repeated, {"one": self.A, "two": self.B}),
            ("bracketed list", listed, {"one": self.A, "two": self.B}),
            ("malformed entry in list", bad_first, {"one": None, "two": self.B}),
            ("malformed repeated block", bad_repeated, {"one": None, "two": self.B}),
        ):
            with self.subTest(name):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two")
                self.a.add(2, 2, "GENERIC", "MODEL", content=content)
                self.assertEqual(self.children(), expected)

    def test_other_values_of_a_created_object_do_not_hide_its_id(self):
        words, ident = "Created the following subagent:\n", '"conversationId": "%s"' % self.A
        for name, rest in (
            ("braces in a string", ', "workspaceUris": ["file:///home/alex/{demo}"]}'),
            ("one brace in a string", ', "role": "a { b"}'),
            ("nested object", ', "meta": {"x": 1}}'),
            ("cut off after the id", ', "workspaceUris": ["file:///ho'),
        ):
            with self.subTest(name):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two")
                self.a.add(2, 2, "GENERIC", "MODEL", content=words + "{" + ident + rest)
                self.a.created(3, 3, self.B)
                self.assertEqual(self.children(), {"one": self.A, "two": self.B})

    def test_an_entry_without_an_id_uses_up_only_its_own_spawn(self):
        for name, entry in (("null", None), ("text", "x"), ("no id", {"role": "fix {x}"}), ("nested", {"m": {}})):
            with self.subTest(name):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two", "three")
                self.a.add(2, 2, "GENERIC", "MODEL", content="Created the following subagents:\n" + json.dumps(
                    [{"conversationId": self.A}, entry, {"conversationId": self.B}]))
                self.assertEqual(self.children(), {"one": self.A, "two": None, "three": self.B})

    def test_a_list_that_cannot_be_read_to_its_end_uses_up_one_spawn_there(self):
        for start, expected in (("", {"one": None, "two": self.B}),
                                ('{"conversationId": "%s"}, ' % self.A, {"one": self.A, "two": None})):
            with self.subTest(start):
                self.a = fx.Antigravity()
                self.invoke(1, "one", "two")
                self.a.add(2, 2, "GENERIC", "MODEL", content="Created the following subagents:\n[" + start + "{bad")
                self.a.created(3, 3, self.B)
                self.assertEqual(self.children(), expected)

    def test_a_call_with_an_empty_list_of_agents_has_no_spawn(self):
        self.a.model(1, 1, 10, 0, 5, tool_calls=[{"name": "invoke_subagent", "args": {"Subagents": []}}])
        self.invoke(2, "one")
        self.a.created(3, 3, self.A)
        self.assertEqual(self.children(), {"one": self.A})

    def test_failed_batched_call_closes_its_spawns_only_when_no_other_tool_ran(self):
        self.a.model(1, 1, 10, 0, 5, tool_calls=[{
            "name": "invoke_subagent",
            "args": {"Subagents": [{"Role": "one"}, {"Role": "two"}]},
        }])
        self.a.add(2, 2, "GENERIC", "MODEL", "ERROR", content="")
        self.invoke(4, "three")
        self.a.created(5, 5, self.A)
        self.assertEqual(self.children(), {"one": None, "two": None, "three": self.A})

        self.a = fx.Antigravity()
        self.a.model(1, 1, 10, 0, 5, tool_calls=[
            {"name": "invoke_subagent", "args": {"Subagents": [{"Role": "one"}, {"Role": "two"}]}},
            {"name": "view_file", "args": {}},
        ])
        self.a.add(2, 2, "GENERIC", "MODEL", "ERROR", content="")
        self.a.created(3, 3, self.A)
        self.a.created(4, 4, self.B)
        self.assertEqual(self.children(), {"one": self.A, "two": self.B})

    def test_long_content_takes_linear_time(self):
        words = "Created the following subagent:"
        texts = [(unit * (200000 // len(unit) + 1))[:200000] for unit in (
            words, words + "{", words + " ", words + '{"conversationId"', "sender=", "sender=a-")]
        texts += [words + "{" + '"conversationId" ' * 12000, words + " " * 200000, words + '{"conversationId"' + (
            " " * 200000), words + '{"conversationId":"' + "a" * 200000]
        plural = "Created the following subagents:"
        texts += [plural + "[" * 200000, plural + "[" + " " * 200000, (plural + "[{") * 6000,
                  plural + '[{"a":"' + "{" * 200000]
        for text in texts:
            with self.subTest(text[:60]):
                self.a = fx.Antigravity()
                self.a.add(0, 0, "SYSTEM_MESSAGE", "SYSTEM", content=text)
                self.invoke(1, "one")
                self.a.add(2, 2, "GENERIC", "MODEL", content=text)
                started = time.perf_counter()
                self.assertEqual(self.children(), {"one": None})
                self.assertLess(time.perf_counter() - started, 0.5)


class DefinitionTest(TempHome):
    def write(self, name, text):
        return fx.write_text(os.path.join(self.home, *name.split("/")), text)

    def one(self, name, text):
        """The (name, model, effort) of the definition in one file, or the warnings when it gives none."""
        path = self.write(name, text)
        records = self.records()
        found = [(r["name"], r["model"], r["effort"]) for r in pick(records, "definition") if r["path"] == path]
        return found[0] if found else records[-1]["warnings"]

    def claude_agent(self, text):
        return self.one(".claude/agents/file-name.md", text)

    def codex_agent(self, text):
        return self.one(".codex/agents/file-name.toml", text)

    def test_fixture_definitions_follow_hello(self):
        facts = fx.build_home(self.home)
        records = self.records()
        count = len(facts["definitions"])
        self.assertEqual(records[1:1 + count], facts["definitions"])
        self.assertEqual(len(pick(records, "definition")), count)
        self.assertEqual(records[-1]["warnings"], [])

    def test_no_other_value_of_a_settings_file_comes_out(self):
        facts = fx.build_home(self.home)
        damaged = [self.write(".claude/agents/broken.md", "---\nmodel: " + fx.SECRETS[0]),
                   self.write(".claude/settings.json", '{"model": "opus", "apiKey": "%s"' % fx.SECRETS[1]),
                   self.write(".codex/agents/broken.toml", 'text = """' + fx.SECRETS[2]),
                   self.write(".codex/config.toml", fx.SECRETS[3])]
        records = self.records()
        output = json.dumps(records)
        for secret in facts["secrets"]:
            self.assertNotIn(secret, output)
        self.assertEqual(records[-1]["warnings"], ["definition not read: " + path for path in damaged])

    def test_names_fall_back_to_the_file_name(self):
        self.assertEqual(self.claude_agent("---\nmodel: opus\n---\n"), ("file-name", "opus", None))
        self.assertEqual(self.codex_agent('model = "gpt-6-luna"\n'), ("file-name", "gpt-6-luna", None))

    def test_simple_values(self):
        for text, model in (("opus", "opus"), ("'opus'", "opus"), ('"opus"  # note', "opus"), ("opus # note", "opus"),
                            ("a#b", "a#b"), ("", None), ('""', None), ("  ", None), ("# note", None)):
            with self.subTest(text):
                self.assertEqual(self.claude_agent("---\r\nmodel: %s\r\n---\r\n" % text)[1], model)
                if text not in ("opus", "opus # note", "a#b"):
                    self.assertEqual(self.codex_agent("model = %s\n" % text)[1], model)

    def test_front_matter_ends_at_the_next_marker(self):
        self.assertEqual(self.claude_agent("---\nname: a\n---\nmodel: opus\n---\n"), ("a", None, None))
        self.assertEqual(self.claude_agent('---\ntext: """\nmodel: wrong\n"""\nmodel: opus\n---\n')[1], "opus")

    def test_keys_inside_toml_values_and_tables_are_not_read(self):
        cases = (
            'a = """\nmodel = "wrong"\n"""', "a = '''\nmodel = \"wrong\"\n'''",
            'a = """x \\""" \nmodel = "wrong"\n"""', "a = \"'''\"", "a = '\"\"\"'", '# """',
            'a = [\n ["x"],\n "[",\n]', 'a = """one""" # """', 'model_name = "wrong"', 'b.model = "wrong"')
        for before in cases:
            with self.subTest(before):
                self.assertEqual(self.codex_agent(before + '\nmodel = "right"\n[t]\nmodel_reasoning_effort = "high"\n'),
                                 ("file-name", "right", None))

    def test_settings_without_a_model_or_an_effort_give_no_record_and_no_warning(self):
        self.assertEqual(self.one(".claude/settings.json", '{"model": 5, "effortLevel": ["high"]}'), [])
        self.assertEqual(self.one(".codex/config.toml", '[profiles.x]\nmodel = "x"\n'), [])
        self.assertEqual(self.one(".codex/config.toml", 'model_reasoning_effort = "high"\n'), ("main", None, "high"))

    def test_only_the_start_of_a_large_file_is_read(self):
        long = 'text = """\n' + "x\n" * collector._DEFINITION_BYTES + '"""\n'
        self.assertEqual(self.codex_agent('model = "right"\n' + long + 'model_reasoning_effort = "high"\n'),
                         ("file-name", "right", None))

    def test_the_line_on_which_a_large_file_is_cut_is_dropped(self):
        start = 'name = "a"\n'
        comment = "#" * (collector._DEFINITION_BYTES - len(start) - len('\nmodel = "gpt')) + "\n"
        self.assertEqual(self.codex_agent(start + comment + 'model = "gpt-6-luna"\n'), ("a", None, None))

    def test_a_byte_order_mark_is_removed(self):
        self.assertEqual(self.claude_agent("\ufeff---\nmodel: opus\n---\n"), ("file-name", "opus", None))

    def test_a_file_that_cannot_be_read_gives_one_warning(self):
        folder = os.path.join(self.home, ".claude", "agents")
        os.makedirs(os.path.join(folder, "folder.md"))
        os.symlink(os.path.join(self.home, "missing"), os.path.join(folder, "gone.md"))
        records = self.records()
        self.assertEqual([r["k"] for r in records], ["hello", "bye"])
        self.assertEqual(records[-1]["warnings"], [
            "definition not read: " + os.path.join(folder, name) for name in ("folder.md", "gone.md")])


class FolderTest(TempHome):
    """Folders that the collector cannot or does not read are named in the warnings."""

    def closed(self, *parts):
        """Make a folder that nobody can read and return its path."""
        path = os.path.join(self.home, *parts)
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o700)
        return path

    def warnings(self):
        return self.records()[-1]["warnings"]

    @needs_permissions
    def test_definitions_folder_without_read_permission(self):
        path = self.closed(".claude", "agents")
        self.assertEqual(self.warnings(), ["definitions not read: " + path])

    @needs_permissions
    def test_transcript_folder_without_read_permission(self):
        path = self.closed(".claude", "projects", "p")
        self.assertEqual(self.warnings(), ["folder not read: %s (PermissionError)" % path])

    @needs_permissions
    def test_conversations_folder_without_read_permission(self):
        path = self.closed(".gemini", "antigravity", "brain")
        self.assertEqual(self.warnings(), ["folder not read: %s (PermissionError)" % path])

    @needs_permissions
    def test_one_conversation_without_read_permission(self):
        brain = os.path.join(self.home, ".gemini", "antigravity", "brain")
        fx.write_lines(os.path.join(brain, "c2", ".system_generated", "logs", "transcript.jsonl"), fx._conversation())
        os.makedirs(os.path.join(brain, "no-logs"))
        fx.write_text(os.path.join(brain, "a-file"), "text")
        path = self.closed(".gemini", "antigravity", "brain", "c1")
        records = self.records()
        self.assertEqual(records[-1]["warnings"], [
            "folder not read: %s (PermissionError)" % os.path.join(path, ".system_generated", "logs")])
        self.assertEqual([r["id"] for r in pick(records, "thread")], ["c2"])

    def test_a_linked_folder_is_named_and_not_followed(self):
        outside = os.path.join(self.home, "elsewhere")
        fx.write_lines(os.path.join(outside, "p", "s1.jsonl"), fx._session_1())
        fx.write_lines(os.path.join(outside, "2026", "rollout-x.jsonl"), fx._codex_main())
        links = [os.path.join(self.home, ".claude", "projects", "p"),
                 os.path.join(self.home, ".codex", "sessions", "2026")]
        for link in links:
            os.makedirs(os.path.dirname(link))
            os.symlink(os.path.join(outside, os.path.basename(link)), link)
        records = self.records()
        self.assertEqual([r["k"] for r in records], ["hello", "bye"])
        self.assertEqual(records[-1]["warnings"], ["folder not read: %s (symbolic link)" % link for link in links])

    @needs_links
    def test_a_linked_part_of_a_conversation_path_is_named_and_not_followed(self):
        outside = os.path.join(self.home, "elsewhere")
        fx.write_lines(os.path.join(outside, ".system_generated", "logs", "transcript.jsonl"), fx._conversation())
        brain = os.path.join(self.home, ".gemini", "antigravity", "brain")
        links = {os.path.join(brain, "c1"): outside,
                 os.path.join(brain, "c2", ".system_generated"): os.path.join(outside, ".system_generated"),
                 os.path.join(brain, "c3", ".system_generated", "logs"): os.path.join(outside, ".system_generated",
                                                                                      "logs")}
        for link, target in links.items():
            os.makedirs(os.path.dirname(link), exist_ok=True)
            os.symlink(target, link)
        fx.write_lines(os.path.join(brain, "c4", ".system_generated", "logs", "transcript.jsonl"), fx._conversation())
        records = self.records()
        self.assertEqual(sorted(records[-1]["warnings"]),
                         ["folder not read: %s (symbolic link)" % link for link in sorted(links)])
        self.assertEqual([r["id"] for r in pick(records, "thread")], ["c4"])
        self.assertEqual(len(pick(records, "file")), 1)


class RegularFileTest(TempHome):
    """A path with the right name is opened only when it is a regular file."""

    def places(self):
        """One path for each kind of file that gives a ``file`` record."""
        return [os.path.join(self.home, *parts) for parts in (
            (".claude", "projects", "p", "s1.jsonl"),
            (".claude", "projects", "p", "s1", "workflows", "wf_1.json"),
            (".codex", "archived_sessions", "rollout-y.jsonl.zst"),
            (".codex", "sessions", "rollout-x.jsonl"),
            (".gemini", "antigravity", "brain", "c1", ".system_generated", "logs", "transcript.jsonl"))]

    def records_in_time(self):
        """Run the collector in a thread, so that a run that waits for ever fails the test and does not hang it."""
        found = []
        thread = threading.Thread(target=lambda: found.append(self.records()), daemon=True)
        thread.start()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "the run did not end")
        return found[0]

    def check_skipped(self, records, paths):
        self.assertEqual([r["k"] for r in records], ["hello"] + ["file"] * len(paths) + ["bye"])
        self.assertEqual({r["path"]: r["skipped"] for r in pick(records, "file")},
                         dict.fromkeys(paths, "not a regular file"))

    @needs_fifo
    def test_a_fifo_is_skipped_and_does_not_block_the_run(self):
        for path in self.places():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.mkfifo(path)
        self.check_skipped(self.records_in_time(), self.places())

    @needs_links
    def test_a_link_to_a_regular_file_is_skipped(self):
        sources = (fx._session_1(), [{"runId": "wf_1"}], fx._codex_main(), fx._codex_main(), fx._conversation())
        for number, (path, lines) in enumerate(zip(self.places(), sources)):
            source = fx.write_lines(os.path.join(self.home, "elsewhere", str(number)), lines)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.symlink(source, path)
        self.check_skipped(self.records_in_time(), self.places())

    @needs_links
    def test_a_link_with_zst_name_is_skipped_as_not_regular_without_zstd(self):
        path = self.places()[2]
        source = fx.write_lines(os.path.join(self.home, "elsewhere", "rollout.jsonl"), fx._codex_main())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(source, path)
        with mock.patch.dict(sys.modules, {"compression": None, "zstandard": None}), \
                mock.patch.object(collector, "_zstd_program", return_value=None):
            self.check_skipped(self.records_in_time(), [path])

    @needs_links
    @unittest.skipUnless(os.path.exists("/dev/zero"), "needs /dev/zero")
    def test_a_link_to_an_endless_device_is_not_read(self):
        path = self.places()[0]
        os.makedirs(os.path.dirname(path))
        os.symlink("/dev/zero", path)
        with mock.patch.object(collector, "open", side_effect=AssertionError("opened"), create=True):
            self.check_skipped(self.records_in_time(), [path])

    def agent_type(self, make_sidecar):
        """Return the agent type of a transcript whose sidecar file ``make_sidecar(path, real sidecar)`` makes."""
        folder = os.path.join(self.home, ".claude", "projects", "p", "s", "subagents")
        t = fx.Claude("s", agent="a1")
        t.assistant(1, "msg_1", fx.usage(1, 1))
        fx.write_lines(os.path.join(folder, "agent-a1.jsonl"), t.lines)
        source = fx.write_lines(os.path.join(self.home, "elsewhere.json"), [{"agentType": "Explore"}])
        make_sidecar(source, os.path.join(folder, "agent-a1.meta.json"))
        records = self.records_in_time()
        self.assertEqual([r["skipped"] for r in pick(records, "file")], [None])
        return pick(records, "thread", "a1")["agent_type"]

    def test_a_regular_sidecar_is_read(self):
        self.assertEqual(self.agent_type(shutil.copyfile), "Explore")

    @needs_fifo
    def test_a_sidecar_that_is_a_fifo_is_ignored(self):
        self.assertIsNone(self.agent_type(lambda source, path: os.mkfifo(path)))

    @needs_links
    def test_a_sidecar_that_is_a_link_is_ignored(self):
        self.assertIsNone(self.agent_type(os.symlink))

    @needs_fifo
    def test_a_fifo_that_replaces_the_file_after_the_first_check_does_not_block(self):
        path = fx.write_lines(self.places()[0], fx._session_1())
        regular = os.lstat(path)
        os.remove(path)
        os.mkfifo(path)
        real = os.lstat

        def before_the_swap(name, *args, **options):
            return regular if name == path else real(name, *args, **options)
        with mock.patch.object(collector.os, "lstat", before_the_swap):
            records = self.records_in_time()
        self.assertEqual([r["skipped"] for r in pick(records, "file")], ["not a regular file"])


class ZstdTest(TempHome):
    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.home, ".codex", "archived_sessions", "rollout-x.jsonl")
        fx.write_lines(self.path, fx._codex_main())

    def without_modules(self):
        return mock.patch.dict(sys.modules, {"compression": None, "zstandard": None})

    @unittest.skipUnless(shutil.which("zstd"), "no zstd program")
    def test_archive_gives_the_same_records(self):
        plain = self.records()
        fx.compress(self.path, shutil.which("zstd"))
        os.remove(self.path)
        packed = self.records()
        with self.without_modules():
            by_program = self.records()
        self.assertGreater(len(plain), 10)
        self.assertEqual(plain[1:-2], packed[1:-2])
        self.assertEqual(plain[1:-2], by_program[1:-2])
        self.assertIsNone(packed[-2]["skipped"])

    def test_no_decompressor(self):
        os.rename(self.path, self.path + ".zst")
        with self.without_modules(), mock.patch.object(collector, "_zstd_program", return_value=None):
            records = self.records()
        self.assertEqual([r["k"] for r in records], ["hello", "file", "bye"])
        self.assertEqual(records[1]["skipped"], "no zstd")

    @unittest.skipUnless(shutil.which("zstd"), "no zstd program")
    def test_damaged_archive_is_skipped(self):
        os.rename(self.path, self.path + ".zst")
        with self.without_modules():
            records = self.records()
        self.assertEqual([r["k"] for r in records], ["hello", "file", "bye"])
        self.assertEqual(records[1]["skipped"], "zstd failed")


class RobustnessTest(TempHome):
    def test_bad_lines_are_counted_and_the_rest_is_read(self):
        t = fx.Claude(fx.SESSION_1)
        t.assistant(1, "msg_1", fx.usage(1, 1))
        bad = [b"not json", b'{"type":"assistant",', b'["type","assistant"]', b"\xff\xfe", b"[" * 100000]
        records = self.claude(bad + t.lines)
        self.assertEqual(len(pick(records, "call")), 1)
        self.assertEqual(fields(pick(records, "file")[0], "lines bad_lines skipped"),
                         {"lines": 6, "bad_lines": 5, "skipped": None})

    def test_a_line_that_is_still_being_written_is_not_bad(self):
        path = fx.write_lines(os.path.join(self.home, ".claude", "projects", "p", "s.jsonl"), fx._session_1())
        with open(path, "ab") as handle:
            handle.write(b'{"type":"assistant","mess')
        records = self.records()
        self.assertEqual(pick(records, "file")[0]["bad_lines"], 0)
        self.assertEqual(len(pick(records, "call")), 5)

    def test_wrong_value_types_do_not_raise(self):
        wrong = (None, 5, "x", [], [1], {}, {"type": 3}, True, float("inf"), 10 ** 400)
        claude = ["message", "timestamp", "uuid", "sessionId", "agentId", "promptId", "origin", "error", "attachment",
                  "compactMetadata", "toolUseResult", "customTitle", "prNumber", "totalCostUSD", "subtype"]
        lines = []
        for value in wrong:
            for kind in collector._ClaudeParser.TYPES:
                lines += [{"type": kind, name: value} for name in claude]
            lines += [{"type": "assistant", "message": {"id": "m", "usage": value, "content": value}},
                      {"type": "assistant", "message": {"id": "m", "usage": {"input_tokens": value},
                                                        "content": [{"type": "tool_use", "id": "t", "name": "Agent",
                                                                     "input": value}]}},
                      {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": value}]}}]
        codex = [{"timestamp": value, "type": kind, "payload": dict({"type": inner}, **{name: value})}
                 for value in wrong
                 for kind, inner in (("session_meta", ""), ("turn_context", ""), ("token_usage_record", ""),
                                     ("compacted", ""), ("event_msg", "token_count"), ("event_msg", "task_started"),
                                     ("event_msg", "task_complete"), ("event_msg", "item_completed"),
                                     ("event_msg", "thread_settings_applied"), ("response_item", "function_call"),
                                     ("response_item", "configuration_update"))
                 for name in ("id", "source", "usage", "info", "turn_id", "item", "error", "thread_settings",
                              "arguments", "reasoning", "call_id")]
        self.claude(lines)
        records = self.codex(codex)
        self.assertEqual([r["skipped"] for r in pick(records, "file")], [None, None])
        json.dumps(records, allow_nan=False)

    def test_text_that_is_not_valid_unicode_can_be_stored(self):
        t = fx.Claude(fx.SESSION_1)
        t.user(1, "p1", "half \ud83d emoji", "human")
        text = pick(self.claude(t.lines), "prompt", "p1")["text"]
        self.assertEqual(text.encode("utf-8"), b"half ? emoji")

    def test_unreadable_file_is_reported_and_the_run_goes_on(self):
        target = os.path.join(self.home, ".claude", "projects", "p", "a.jsonl")
        os.makedirs(os.path.dirname(target))
        os.symlink(os.path.join(self.home, "missing"), target)
        os.makedirs(os.path.join(self.home, ".claude", "projects", "p", "s", "workflows"))
        records = self.claude(fx._session_1())
        skipped = {os.path.basename(r["path"]): r["skipped"] for r in pick(records, "file")}
        self.assertEqual(skipped, {"a.jsonl": "not a regular file", fx.SESSION_1 + ".jsonl": None})
        self.assertEqual(records[-1]["k"], "bye")

    @needs_permissions
    def test_file_without_read_permission(self):
        path = fx.write_lines(os.path.join(self.home, ".claude", "projects", "p", "a.jsonl"), fx._session_1())
        os.chmod(path, 0)
        self.assertEqual([r.get("skipped") for r in self.records()[1:-1]], ["PermissionError"])

    def test_an_error_inside_one_file_does_not_end_the_run(self):
        self.claude(fx._session_1())
        with mock.patch.object(collector._ClaudeParser, "finish", side_effect=KeyError("x")):
            records = self.records()
        self.assertEqual([r["k"] for r in records], ["hello", "file", "bye"])
        self.assertEqual(records[1]["skipped"], "KeyError")

    def test_bad_run_file_and_bad_sidecar(self):
        base = os.path.join(self.home, ".claude", "projects", "p", "s")
        fx.write_lines(os.path.join(base, "workflows", "wf.json"), [b"{"])
        t = fx.Claude("s", agent="a1")
        t.assistant(1, "msg_1", fx.usage(1, 1))
        fx.write_lines(os.path.join(base, "subagents", "agent-a1.jsonl"), t.lines)
        fx.write_lines(os.path.join(base, "subagents", "agent-a1.meta.json"), [b"{"])
        records = self.records()
        self.assertEqual([r["bad_lines"] for r in pick(records, "file")], [0, 1])
        self.assertIsNone(pick(records, "thread", "a1")["agent_type"])

    def test_no_transcripts_at_all(self):
        self.assertEqual([r["k"] for r in self.records()], ["hello", "bye"])


class _NeverCopied:
    """A file status whose ctime is its mtime, as for a file that was last written at its mtime."""

    def __init__(self, status):
        self._status = status
        self.st_ctime = status.st_mtime

    def __getattr__(self, name):
        return getattr(self._status, name)


class OptionsTest(TempHome):
    def setUp(self):
        super().setUp()
        self.facts = fx.build_home(self.home)
        # The fixture files are new on disk: a test cannot give a file an old ctime. So the tests that need old
        # files read the status through this stand-in.
        real_lstat = os.lstat
        patcher = mock.patch.object(collector.os, "lstat", lambda *args, **kw: _NeverCopied(real_lstat(*args, **kw)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_since_leaves_out_older_files(self):
        def paths(since):
            return {r["path"] for r in self.records(since=since) if r["k"] == "file"}
        everything = set(self.facts["paths"].values())
        self.assertEqual(paths(self.facts["old_mtime"]), everything)
        self.assertEqual(paths(self.facts["old_mtime"] + 1), everything - {self.facts["paths"]["codex_old"]})
        self.assertEqual(paths(self.facts["mtime"] + 1), set())

    def test_run_file_and_sidecar_with_since(self):
        agent = self.facts["paths"]["agent"]
        later = self.facts["mtime"] + 100
        os.utime(agent, (later, later))
        records = self.records(since=later)
        self.assertEqual([r["path"] for r in pick(records, "file")], [agent])
        self.assertEqual(pick(records, "thread", fx.AGENT)["agent_type"], "explorer")
        os.utime(self.facts["paths"]["run"], (later, later))
        self.assertEqual(len(pick(self.records(since=later), "run")), 1)

    def test_only_the_definitions_come_out_when_no_transcript_changed(self):
        records = self.records(since=self.facts["mtime"] + 10 ** 9)
        self.assertEqual(records[1:-1], self.facts["definitions"])
        self.assertEqual((records[-1]["files"], records[-1]["records"]), (0, len(self.facts["definitions"])))

    def test_no_text(self):
        with_text, without = self.records(), self.records(store_text=False)
        self.assertTrue(any(r["text"] for r in pick(with_text, "prompt")))
        self.assertEqual({r["text"] for r in pick(without, "prompt")}, {None})
        self.assertEqual([r["chars"] for r in pick(with_text, "prompt")],
                         [r["chars"] for r in pick(without, "prompt")])

    def test_tools(self):
        for tool in collector.TOOLS:
            self.assertEqual({r["tool"] for r in self.records(tools=(tool,)) if "tool" in r}, {tool})

    def test_home_wins_over_the_environment_which_wins_over_the_default(self):
        with tempfile.TemporaryDirectory() as empty:
            settings = {"HOME": empty, "CLAUDE_CONFIG_DIR": os.path.join(self.home, ".claude"),
                        "CODEX_HOME": os.path.join(self.home, ".codex")}
            with mock.patch.dict(os.environ, settings):
                found = list(collector.collect())
                self.assertEqual({r["path"] for r in pick(found, "file")},
                                 {path for name, path in self.facts["paths"].items()
                                  if not name.startswith("antigravity")})
                self.assertEqual(pick(found, "definition"), self.facts["definitions"])
                nothing = list(collector.collect(home=empty))
            with mock.patch.dict(os.environ, {"HOME": self.home}):
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                os.environ.pop("CODEX_HOME", None)
                self.assertEqual(list(collector.collect())[-1]["files"], self.facts["files"])
        self.assertEqual([r["k"] for r in nothing], ["hello", "bye"])


class MainTest(TempHome):
    def setUp(self):
        super().setUp()
        self.facts = fx.build_home(self.home)

    def test_output_is_ascii_json_lines(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = collector.main(["--home", self.home, "--tools", "claude", "--no-text"])
        lines = out.getvalue().splitlines()
        records = [json.loads(line) for line in lines]
        self.assertEqual(code, 0)
        self.assertTrue(out.getvalue().isascii())
        self.assertNotIn(": ", lines[1])
        self.assertEqual((records[0]["k"], records[-1]["k"]), ("hello", "bye"))
        self.assertEqual({r["tool"] for r in records if "tool" in r}, {"claude"})
        self.assertEqual({r["text"] for r in records if r["k"] == "prompt"}, {None})

    def from_stdin(self, since):
        with open(COLLECTOR, "rb") as source:
            run = subprocess.run([sys.executable, "-", "--since", str(since), "--home", self.home], stdin=source,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        records = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual((records[0]["k"], records[-1]["k"]), ("hello", "bye"))
        return records

    def test_source_on_stdin_as_the_hub_sends_it(self):
        self.assertEqual(self.from_stdin(time.time() + 3600)[-1]["files"], 0)

    def test_file_that_came_to_this_disk_after_since_is_read_although_its_mtime_is_older(self):
        # The fixture files are new on disk, and one has an mtime before ``since``: like a session file that
        # another machine wrote some time ago and that was copied here a moment ago.
        records = self.from_stdin(self.facts["old_mtime"] + 1)
        self.assertEqual(records[-1]["files"], self.facts["files"])
        self.assertIn(self.facts["paths"]["codex_old"], [r["path"] for r in pick(records, "file")])

    def test_closed_pipe_gives_no_traceback(self):
        process = subprocess.Popen([sys.executable, COLLECTOR, "--home", self.home],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        process.stdout.close()
        errors = process.stderr.read()
        process.stderr.close()
        self.assertEqual((process.wait(), errors), (0, b""))

    def test_reading_changes_nothing(self):
        def state():
            return {os.path.join(folder, name): os.stat(os.path.join(folder, name)).st_mtime_ns
                    for folder, _, names in os.walk(self.home) for name in names}
        before = state()
        self.records()
        self.assertEqual(state(), before)

    def test_only_the_standard_library_and_python_38_syntax(self):
        with open(COLLECTOR, encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), feature_version=(3, 8))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add(node.module.split(".")[0])
            elif isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "__file__")
        optional = {"compression", "zstandard"}
        standard = {"__future__", "argparse", "calendar", "io", "json", "math", "os", "platform", "re", "shutil",
                    "socket", "stat", "subprocess", "sys", "time", "typing"}
        self.assertEqual(names - optional - standard, set())


class MaskTest(TempHome):
    """The values are invented and are put together here so that no secret scanner stops on this file."""

    BODY = "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv1Wx2"

    def test_each_shape(self):
        body = self.BODY
        cases = {
            "sk-" + body: "", "sk-" + "ant-api03-" + body: "", "ghp" + "_" + body: "", "gho" + "_" + body: "",
            "ghs" + "_" + body: "", "github" + "_pat_" + body: "", "xoxb" + "-123-" + body: "",
            "xoxp" + "-123-" + body: "", "AKIA" + "ABCDEFGHIJKLMNOP": "", "AIza" + body: "",
            "eyJ" + body + "." + body + "." + body: "", "Bearer " + body: "Bearer ",
            "password=" + body: "password=", "DB_PASSWD=" + body: "DB_PASSWD=",
            "client_secret: " + body: "client_secret: ",
            "ACCESS_TOKEN=" + body: "ACCESS_TOKEN=", "api_key='" + body + "'": "api_key=",
            '"apiKey": "' + body + '"': '"apiKey": ', 'password="two words ' + body + '"': "password=",
            "-----BEGIN RSA " + "PRIVATE KEY-----\n" + body + "\n-----END RSA " + "PRIVATE KEY-----": "",
            "-----BEGIN " + "PRIVATE KEY-----\n" + body: "",
        }
        for secret, kept in cases.items():
            with self.subTest(kept or secret[:6]):
                masked = collector.mask("use " + secret)
                self.assertEqual(masked, "use " + kept + "[masked]")

    def check(self, cases):
        for text, masked in cases:
            with self.subTest(masked):
                self.assertEqual(collector.mask(text), masked)

    def test_a_secret_directly_after_an_underscore_or_a_letter_of_another_script(self):
        body = self.BODY
        secrets = ("sk-" + body, "ghp" + "_" + body, "xoxb" + "-123-" + body, "AKIA" + "ABCDEFGHIJKLMNOP",
                   "AIza" + body, "eyJ" + body + "." + body, "glpat" + "-" + body)
        self.check([(before + secret, before + "[masked]") for before in ("key_", "\u9375", "\u30ad\u30fc")
                    for secret in secrets])
        self.check([("\u9375Bearer " + body, "\u9375Bearer [masked]")])

    def test_password_in_an_escaped_json_string(self):
        for slashes in ("\\", "\\" * 3):
            quote = slashes + '"'
            text = "{" + quote + "password" + quote + ": " + quote + "%s" + quote + ", " + quote + "n" + quote + ": 1}"
            self.check([(text % self.BODY, text.replace(quote + "%s" + quote, "[masked]"))])

    def test_value_after_a_command_line_flag(self):
        body = self.BODY
        for flag in ("--password", "--token", "--api-key", "--secret"):
            self.check([("run %s %s --verbose" % (flag, body), "run %s [masked] --verbose" % flag),
                        ("run %s=%s --verbose" % (flag, body), "run %s=[masked] --verbose" % flag),
                        ("run %s '%s!x y' now" % (flag, body), "run %s [masked] now" % flag),
                        ('run %s \\"%s\\" now' % (flag, body), "run %s [masked] now" % flag)])
        self.check([("--password " + body + "!tail; ls", "--password [masked]; ls")])
        for flag in ("--access-token", "--auth-token", "--client-secret", "--db-password", "--github_token",
                     "--aws-secret-access-api-key"):
            self.check([("run %s %s --verbose" % (flag, body), "run %s [masked] --verbose" % flag)])

    def test_basic_authorization(self):
        value = self.BODY + "=="
        self.check([("-H 'Authorization: Basic " + value + "' -v", "-H 'Authorization: Basic [masked]' -v"),
                    ('{"Authorization": "Basic ' + value + '"}', '{"Authorization": "Basic [masked]"}')])

    def test_password_in_a_url(self):
        body = self.BODY
        self.check([("get https://alex:" + body + "@git.example/a/b", "get https://alex:[masked]@git.example/a/b"),
                    ("redis://:" + body + "@db.example:6379/0", "redis://:[masked]@db.example:6379/0"),
                    ("db://alex:" + body + "@x@db.example/a", "db://alex:[masked]@db.example/a"),
                    ("https://x-token:" + body + "@git.example/a", "https://x-token:[masked]@git.example/a")])

    def test_tokens_that_only_their_prefix_shows(self):
        for prefix in ("sk" + "_live_", "sk" + "_test_", "rk" + "_live_", "glpat" + "-", "ya29" + ".", "hf" + "_",
                       "npm" + "_"):
            self.check([("use " + prefix + self.BODY + " now", "use [masked] now")])

    def test_user_and_password_option(self):
        pw = "Sup3rSecretPw"
        for flag in ("-u", "--user"):
            self.check([
                ("curl %s alex:%s https://example.test" % (flag, pw),
                 "curl %s alex:[masked] https://example.test" % flag),
                ("curl %s 'alex:two words %s' -v" % (flag, pw), "curl %s 'alex:[masked]' -v" % flag),
                ('curl %s "alex:it\'s %s" -v' % (flag, pw), 'curl %s "alex:[masked]" -v' % flag),
                ('{"cmd": "curl %s \\"alex:%s\\" -v"}' % (flag, pw),
                 '{"cmd": "curl %s \\"alex:[masked]\\" -v"}' % flag),
                ('{\\"cmd\\": \\"curl %s alex:%s\\"}' % (flag, pw),
                 '{\\"cmd\\": \\"curl %s alex:[masked]\\"}' % flag),
                ("curl %s :%s; ls" % (flag, pw), "curl %s :[masked]; ls" % flag)])

    def test_cookie_headers(self):
        value = "session=abc123def456; theme=dark"
        self.check([
            ("Cookie: " + value, "Cookie: [masked]"),
            ("Set-Cookie: sid=abc123def456; Path=/", "Set-Cookie: [masked]"),
            ("GET /\ncookie: " + value + "\nHost: example.test", "GET /\ncookie: [masked]\nHost: example.test"),
            ("curl -H 'Cookie: " + value + "' https://example.test", "curl -H 'Cookie: [masked]' https://example.test"),
            ('-H "SET-COOKIE: sid=\\"abc123\\"; a=it\'s" -v', '-H "SET-COOKIE: [masked]" -v'),
            ('Cookie: sid="abc123def456"; theme=dark', "Cookie: [masked]"),
            ('{"Cookie": "' + value + '==", "n": 1}', '{"Cookie": "[masked]", "n": 1}'),
            ("{'cookie': '" + value + "', 'n': 1}", "{'cookie': '[masked]', 'n': 1}"),
            ('{\\"Cookie\\": \\"' + value + '\\", \\"n\\": 1}',
             '{\\"Cookie\\": \\"[masked]\\", \\"n\\": 1}'),
            ('"A: b\\r\\nCookie: ' + value + '", "n"', '"A: b\\r\\nCookie: [masked]", "n"')])

    def test_more_labels(self):
        body = self.BODY
        for label in ("DB_PASS=", "DB_PASS: ", "mail.pass: ", "MYSQL_PWD=", "GPG_PASSPHRASE=", "passphrase: ", "Pwd=",
                      "pass=", "--pass=", "db-pass=", "AccountKey=", "SharedAccessKey=", "PRIVATE_KEY=",
                      "private-key: ", "privateKey=",
                      "access_key=", "aws_secret_access_key = ", "client_secret=", "credentials=",
                      "AWS_CREDENTIALS="):
            self.check([("Set %s%s; go on" % (label, body), "Set %s[masked]; go on" % label),
                        ("Set %s'two words %s' and go on" % (label, body), "Set %s[masked] and go on" % label)])
        self.check([
            ("Server=db.test;Uid=alex;Pwd=" + body + ";Database=a", "Server=db.test;Uid=alex;Pwd=[masked];Database=a"),
            ("AccountName=a;AccountKey=" + body + "/+==;Suffix=b", "AccountName=a;AccountKey=[masked];Suffix=b"),
            ("Name=a;SharedAccessKeyName=Root;SharedAccessKey=" + body + "=",
             "Name=a;SharedAccessKeyName=Root;SharedAccessKey=[masked]"),
            ("{user: 'alex', pass: '" + body + "'}", "{user: 'alex', pass: [masked]}"),
            ('{\\"pass\\": \\"' + body + '\\", \\"n\\": 1}', '{\\"pass\\": [masked], \\"n\\": 1}'),
            ("A=1\\npass=" + body, "A=1\\npass=[masked]"),
            ("db://db_pass:" + body + "@db.example/a", "db://db_pass:[masked]@db.example/a")])

    def test_ordinary_text_beside_the_newer_shapes_is_kept(self):
        for text in (
                "git push -u origin main, then curl -u alex and curl --user alex https://example.test",
                "Open it with -u https://example.test/a or --user-agent alex:1 or --username alex:1",
                "Fix the cookie: it expires too early. The Cookie: header and cookies: a=b stay",
                "The password is wrong, pass the test and the bypass: none and compass=north",
                "Run pwd; ls and read PASSED: 12 tests, pass: 12, keyboard: us, monkey=1",
                "Open src/private_key_loader.py and the access key page. First pass: read it",
                "if pass == other: use fetch(url, {credentials: 'include'})"):
            with self.subTest(text):
                self.assertEqual(collector.mask(text), text)

    def test_ordinary_text_is_kept(self):
        for text in (
                "Fix the task-list in risk-model.py, then ask why the token count is high",
                "Put the desk-lamp next to the task-list and the risk-model",
                "Commit 0123456789abcdef0123456789abcdef01234567 of 11111111-1111-4111-8111-111111111111",
                "Read /home/alex/proj/src/token_count.py and ~/.cache/hf_hub/desk_test_results.json",
                "Clone https://git.example/alex/proj or http://localhost:8080/@alex/page?mail=alex@buildbox",
                "Copy it to alex@buildbox and git@git.example:alex/proj",
                "Run it with --token count --secret --verbose, --password-file notes.txt and hf_x",
                "Run it with --max-tokens 100000000 --token-budget 20000000 and --no-password-prompt yesplease",
                "Set npm_config_registry before npm_lifecycle_event, then call hf_hub_download",
                "Basic authentication is off, and the bearer of the news is late"):
            with self.subTest(text):
                self.assertEqual(collector.mask(text), text)

    def test_long_lines_are_masked_in_linear_time(self):
        units = (" ", '"', "a:", "://", "--password ", "://a:", "_eyJaaaaa", "\\", "password",
                 "-u ", "-u a", "-u a:", "-u \"a:", "--user \\'a:b", "Cookie:", "Cookie: a=", "Cookie: a=\"",
                 "'Cookie: a=\\", "cookie: a=b'\n", "_pass", "pass ", "_pass=", "pwd:", "credentials ",
                 "access_key: \\")
        lines = [(unit * (200000 // len(unit) + 1))[:200000] for unit in units]
        heads = ("-u", "-u a:", "-u 'a:", "Cookie:", "Cookie: a=", "'Cookie: a=", "_pass", "pass=", "private_key:")
        lines += [head + unit * 200000 for head in heads for unit in (" ", "\\", "=")]
        for line in lines:
            with self.subTest(line[:20]):
                start = time.perf_counter()
                collector.mask(line)
                # Quadratic time is near a minute at this length; a slow CI machine needs just over 1 s.
                self.assertLess(time.perf_counter() - start, 5.0)

    def test_preview_masks_before_it_cuts(self):
        secret = "ghp" + "_" + self.BODY
        text = "x" * 190 + " " + secret + " end " + "y" * 300
        t = fx.Claude(fx.SESSION_1)
        t.user(1, "p1", text, "human")
        prompt = pick(self.claude(t.lines), "prompt", "p1")
        self.assertEqual(prompt["chars"], len(text))
        self.assertEqual(prompt["text"], ("x" * 190 + " [masked]"))

    def test_a_secret_that_the_window_cuts_is_dropped(self):
        key = "-----BEGIN " + "PRIVATE KEY-----"
        key += "A" * (1908 - 2 * len(key) + 2) + key.replace("BEGIN", "END")
        text = key + " " + "x" * 60 + " postgres://admin:hunter2" + "secret@db.example.test/app"
        self.assertEqual(text.index("@"), collector._MASK_WINDOW)
        self.assertEqual(collector._short(text), "[masked] " + "x" * 60)

    def test_the_last_word_is_dropped_only_when_the_window_cuts_the_text(self):
        key = "-----BEGIN " + "PRIVATE KEY-----"
        key += "A" * 1900 + key.replace("BEGIN", "END")
        fits = key + " " + "y" * (collector._MASK_WINDOW - len(key) - 1)
        self.assertEqual(collector._short(fits), "[masked] " + "y" * (len(fits) - len(key) - 1))
        self.assertEqual(collector._short(fits + "y"), "[masked]")
        self.assertEqual(collector._short("z" * 5000), "z" * collector.PREVIEW_CHARS)

    def test_labels_and_titles_are_masked(self):
        t = fx.Claude(fx.SESSION_1)
        t.bare("custom-title", customTitle="Rotate token=" + self.BODY)
        t.assistant(1, "msg_1", fx.usage(1, 1),
                    content=[fx.tool_use("toolu_1", "Agent", description="password=" + self.BODY)])
        self.assertNotIn(self.BODY, json.dumps(self.claude(t.lines)))

    def test_slash_command_name_is_masked(self):
        t = fx.Claude(fx.SESSION_1)
        t.user(1, "p1", "<command-name>/sk-" + self.BODY + "</command-name>", "human")
        self.assertEqual(pick(self.claude(t.lines), "prompt", "p1")["command"], "/[masked]")

    def test_codex_error_text_is_masked(self):
        c = fx.Codex(fx.CODEX_MAIN)
        c.meta(0)
        c.event("task_complete", 1, turn_id="t1", error={"message": "Bad key sk-" + self.BODY})
        self.assertEqual(pick(self.codex(c.lines), "event", "t1:end")["s"], "Bad key [masked]")

    def test_definition_values_are_masked(self):
        secret = "sk-" + self.BODY
        fx.write_json(os.path.join(self.home, ".claude", "settings.json"), {"model": secret})
        fx.write_text(os.path.join(self.home, ".codex", "config.toml"), 'model = "%s"\n' % secret)
        self.assertEqual([(r["tool"], r["model"]) for r in pick(self.records(), "definition")],
                         [("claude", "[masked]"), ("codex", "[masked]")])


class TimeTest(unittest.TestCase):
    def test_forms(self):
        for value, expected in (
                ("2026-01-05T10:00:00.250Z", fx.BASE + 0.25), ("2026-01-05T10:00:00Z", fx.BASE),
                ("2026-01-05T12:30:00+02:30", fx.BASE), ("2026-01-05T09:00:00.5-01:00", fx.BASE + 0.5),
                (int(fx.BASE * 1000) + 250, fx.BASE + 0.25), (fx.BASE, fx.BASE),
                ("yesterday", None), ("2026-13-05T10:00:00Z", None), (None, None), (True, None)):
            with self.subTest(value):
                self.assertEqual(collector._ts(value), expected)


if __name__ == "__main__":
    unittest.main()
