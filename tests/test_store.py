import _path  # noqa: F401

import itertools
import os
import pathlib
import sqlite3
import stat
import tempfile
import unittest
from unittest import mock

from agentledger import store

HELLO = {"k": "hello", "schema": 1, "collector": "0.1.0", "host": "h", "now": 1000.0, "py": "3.9", "since": 0}
BYE = {"k": "bye", "files": 1, "records": 1, "warnings": [], "elapsed": 0.1}
FOLDER = "ssh-0123456789abcdef"
SHORT = "mirror:ssh-01234567"


def record(k, record_id, **fields):
    return dict({"k": k, "tool": "claude", "id": record_id, "mirror": None, "src_ts": 100.0}, **fields)


def call(record_id="msg_1", out=10, **fields):
    return record("call", record_id, **dict({"thread": "t1", "ts": 5.0, "in": 1, "cr": 2, "cw": 3, "cw1h": 4,
                                             "out": out, "think": 1}, **fields))


def definition(record_id="agent:searcher", mtime=100.0, **fields):
    scope, name = record_id.split(":")
    return dict({"k": "definition", "tool": "claude", "id": record_id, "scope": scope, "name": name, "model": "sonnet",
                 "effort": "high", "path": "/home/alex/.claude/agents/%s.md" % name, "mtime": mtime}, **fields)


def run_of(*records):
    return [HELLO] + list(records) + [BYE]


def dump(conn, tables=store.RECORD_TABLES + ("mirror_alias",)):
    return {table: [tuple(row) for row in conn.execute("SELECT * FROM {} ORDER BY 1, 2".format(table))]
            for table in tables}


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)

    def ingest(self, machine, *records, conn=None):
        result = store.ingest(conn or self.conn, machine, iter(run_of(*records)))
        self.assertTrue(result.complete, result.warnings)
        return result

    def row(self, table, record_id, conn=None):
        return (conn or self.conn).execute("SELECT * FROM {} WHERE id = ?".format(table), (record_id,)).fetchone()

    def merged(self, table, first, second):
        """Ingest two (machine, record) copies in a fresh store and return the row."""
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        for machine, copy in (first, second):
            self.ingest(machine, copy, conn=conn)
        return self.row(table, first[1]["id"], conn)

    def assert_wins(self, table, winner, loser, column):
        """The winner's value of ``column`` survives in both arrival orders."""
        for pair in ((winner, loser), (loser, winner)):
            row = self.merged(table, *pair)
            self.assertEqual(row[column], winner[1][column])
            self.assertEqual(row["src_ts"], winner[1]["src_ts"])


class ContractTest(StoreCase):
    def test_contract_keys_reach_their_columns(self):
        self.ingest(
            "laptop", call(speed="fast", tools=2, skill="lint", surprise=[1]),
            record("prompt", "p1", thread="t1", ts=4, origin="human", text="hi", chars=2,
                   flags=["workflow_keyword", "ultra_effort"]),
            record("thread", "t1", kind="main", cwd="/home/alex/proj", stub=False),
            record("spawn", "s1", background=True, label="look"),
            record("run", "r1", agents=3, duration_ms=12.5),
            record("event", "e1", type="tool_error", n=7, s="Bash"),
            {"k": "novelty", "id": "x"})
        row = self.row("calls", "msg_1")
        self.assertEqual([row[c + "_tok"] for c in ("in", "cr", "cw", "cw1h", "out", "think")], [1, 2, 3, 4, 10, 1])
        self.assertEqual((row["machine"], row["mirror"], row["speed"], row["tools"]), ("laptop", None, "fast", 2))
        self.assertEqual(self.row("prompts", "p1")["flags"], "ultra_effort,workflow_keyword")
        self.assertEqual(self.row("threads", "t1")["stub"], 0)
        self.assertEqual(self.row("spawns", "s1")["background"], 1)
        self.assertEqual((self.row("runs", "r1")["agents"], self.row("events", "e1")["n"]), (3, 7.0))

    def test_result_carries_control_records_and_counts(self):
        result = self.ingest("laptop", call("a"), call("b"), record("run", "r1"))
        self.assertEqual((result.hello, result.bye), (HELLO, BYE))
        self.assertEqual(result.counts, {"call": 2, "run": 1})
        self.assertEqual(result.warnings, [])

    def test_file_records_are_upserted_per_machine(self):
        entry = {"k": "file", "tool": "claude", "path": "/home/alex/a.jsonl", "size": 10, "mtime": 1.5, "lines": 2,
                 "bad_lines": 0, "skipped": None}
        self.ingest("laptop", entry)
        self.ingest("buildbox", entry)
        self.ingest("laptop", dict(entry, size=20))
        rows = self.conn.execute("SELECT machine, size, seen_at FROM files ORDER BY machine").fetchall()
        self.assertEqual([tuple(row)[:2] for row in rows], [("buildbox", 10), ("laptop", 20)])
        self.assertTrue(all(row["seen_at"] > 1.6e9 for row in rows))

    def test_malformed_records_are_skipped_with_one_warning_per_kind(self):
        result = self.ingest(
            "laptop", call("good"), call(None), call("no_tool", tool=None), call("bad_ts", ts=[1]),
            call("nan", ts=float("nan")), call("huge", out=2 ** 70), call("word", out="many"),
            record("prompt", "p1", flags="x"), record("prompt", "p2", text={"a": 1}), "not a dict", {"k": ["call"]},
            call("numeric", out="12"), call("surrogate", model="m\ud800"))
        ids = [row["id"] for row in self.conn.execute("SELECT id FROM calls ORDER BY id")]
        self.assertEqual(ids, ["good", "numeric", "surrogate"])
        self.assertEqual(self.row("calls", "numeric")["out_tok"], 12)
        self.assertEqual(result.counts, {"call": 3})
        self.assertEqual(len(result.warnings), 3)
        self.assertTrue(any("call" in text and "6" in text for text in result.warnings), result.warnings)

    def test_numbers_that_no_tool_writes_are_skipped(self):
        result = self.ingest(
            "laptop", call("good", ts=1.7e9), call("negative", out=-1), call("count", out=10 ** 10 + 1),
            call("late", ts=2e11), call("early", ts=-1.0), call("edge", out=10 ** 10, ts=1e11),
            call("source", src_ts=2e11), record("thread", "t7", first_ts=1e11, reported_cost=1e15),
            record("thread", "t8", reported_cost=1e16), record("thread", "t9", first_ts=5e11),
            definition("agent:x", mtime=-5.0))
        self.assertEqual([row["id"] for row in self.conn.execute("SELECT id FROM calls ORDER BY id")], ["edge", "good"])
        self.assertEqual([row["id"] for row in self.conn.execute("SELECT id FROM threads")], ["t7"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM definitions").fetchone()[0], 0)
        self.assertEqual(result.counts, {"call": 2, "thread": 1})
        self.assertEqual(tuple(self.conn.execute("SELECT sum(out_tok), sum(ts) FROM calls").fetchone()),
                         (10 ** 10 + 10, 1e11 + 1.7e9))
        self.assertEqual(self.row("threads", "t7")["reported_cost"], 1e15)

    def test_forget_text_removes_every_preview_and_nothing_else(self):
        self.ingest("laptop", record("prompt", "p1", thread="t1", ts=5.0, text="fix the parser", command="/plan"),
                    record("prompt", "p2", thread="t1", ts=6.0, text=None), record("thread", "t1", title="Parser"))
        before = dump(self.conn, ("threads", "calls"))
        self.assertEqual(store.forget_text(self.conn), 1)
        rows = [tuple(row) for row in self.conn.execute("SELECT id, text, command FROM prompts ORDER BY id")]
        self.assertEqual(rows, [("p1", None, "/plan"), ("p2", None, None)])
        self.assertEqual(dump(self.conn, ("threads", "calls")), before)
        self.assertEqual(store.forget_text(self.conn), 0)
        self.assertFalse(self.conn.in_transaction)

    def test_forget_text_leaves_nothing_in_the_files(self):
        words = "zebra umbrella "
        with tempfile.TemporaryDirectory() as folder:
            conn = store.connect(os.path.join(folder, "ledger.db"))
            self.addCleanup(conn.close)

            def in_files():
                return any(words.encode() in path.read_bytes() for path in pathlib.Path(folder).iterdir())

            prompts = [record("prompt", "p%d" % n, thread="t1", ts=5.0, text=words * 10) for n in range(200)]
            self.assertTrue(store.ingest(conn, "laptop", [HELLO, *prompts, BYE]).complete)
            self.assertTrue(in_files())
            conn.execute("UPDATE prompts SET text = NULL")  # what version 0.1.0 did
            conn.commit()
            reader = sqlite3.connect(os.path.join(folder, "ledger.db"))
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM prompts").fetchone()
            conn.execute("PRAGMA busy_timeout = 50")
            store.forget_text(conn)
            self.assertTrue(in_files(), "the reader still needs the old pages")
            reader.close()
            store.forget_text(conn)
            self.assertFalse(in_files())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM prompts").fetchone()[0], 200)

    def test_values_are_never_run_as_sql(self):
        hostile = "x'); DROP TABLE calls; --"
        self.ingest("laptop", call(hostile, thread=hostile))
        self.assertEqual(self.row("calls", hostile)["thread"], hostile)


class WinnerTest(StoreCase):
    def test_tokens_beat_zero_tokens_even_from_a_mirror(self):
        empty = {"in": 0, "cr": 0, "cw": 0, "cw1h": 0, "think": 0}
        zero = ("buildbox", call(out=0, model="zero", src_ts=1.0, **empty))
        full = ("laptop", call(out=5, model="full", src_ts=9.0, mirror=FOLDER))
        self.assert_wins("calls", full, zero, "model")

    def test_full_thread_beats_stub(self):
        stub = ("laptop", record("thread", "t1", kind="agent", stub=1, src_ts=1.0))
        full = ("laptop", record("thread", "t1", kind="main", stub=0, src_ts=9.0))
        self.assert_wins("threads", full, stub, "kind")
        self.assertEqual(self.merged("threads", full, stub)["stub"], 0)
        self.assertEqual(self.merged("threads", stub, full)["stub"], 0)

    def test_original_beats_mirror_with_more_tokens(self):
        original = ("buildbox", call(out=5, model="original", src_ts=9.0))
        mirror = ("laptop", call(out=50, model="mirror", src_ts=1.0, mirror=FOLDER))
        self.assert_wins("calls", original, mirror, "model")

    def test_larger_token_total_beats_older_source(self):
        larger = ("laptop", call(out=50, model="larger", src_ts=9.0))
        smaller = ("laptop", call(out=5, model="smaller", src_ts=1.0))
        self.assert_wins("calls", larger, smaller, "model")

    def test_older_source_wins_and_missing_source_time_is_the_newest(self):
        for table, kind, column in (("calls", "call", "model"), ("prompts", "prompt", "text"), ("runs", "run", "name")):
            older = ("laptop", record(kind, "x", src_ts=1.0, **{column: "older"}))
            newer = ("laptop", record(kind, "x", src_ts=2.0, **{column: "newer"}))
            unknown = ("laptop", record(kind, "x", src_ts=None, **{column: "unknown"}))
            self.assert_wins(table, older, newer, column)
            self.assert_wins(table, newer, unknown, column)

    def test_last_read_wins_a_full_tie(self):
        first, second = (("laptop", record("run", "r1", status=status)) for status in ("running", "done"))
        self.assertEqual(self.merged("runs", first, second)["status"], "done")
        self.assertEqual(self.merged("runs", second, first)["status"], "running")

    def test_loser_fills_only_what_the_winner_leaves_empty(self):
        winner = ("buildbox", call(out=50, model="big", effort=None, skill=None, src_ts=None))
        loser = ("laptop", call(out=5, model="small", effort="high", skill=None, src_ts=1.0, mirror=FOLDER))
        for pair in ((winner, loser), (loser, winner)):
            row = self.merged("calls", *pair)
            self.assertEqual((row["model"], row["effort"], row["skill"]), ("big", "high", None))
            self.assertEqual((row["machine"], row["mirror"], row["src_ts"]), ("buildbox", None, None))

    def test_full_tie_goes_to_the_machine_whose_name_sorts_first(self):
        first = ("buildbox", record("run", "r1", status="done"))
        second = ("laptop", record("run", "r1", status="running"))
        self.assert_wins("runs", first, second, "status")

    def test_full_tie_of_two_mirrors_goes_by_the_reporting_machine(self):
        # The folder names sort the other way round.
        first = ("buildbox", record("run", "r1", status="done", mirror="ssh-zzz"))
        second = ("laptop", record("run", "r1", status="running", mirror="ssh-aaa"))
        self.assert_wins("runs", first, second, "status")

    def test_empty_flags_are_filled(self):
        winner = ("laptop", record("prompt", "p1", flags=[], src_ts=1.0))
        loser = ("laptop", record("prompt", "p1", flags=["ultra_effort"], src_ts=2.0))
        for pair in ((winner, loser), (loser, winner)):
            self.assertEqual(self.merged("prompts", *pair)["flags"], "ultra_effort")

    def test_copies_inside_one_run_follow_the_same_rules(self):
        copies = [call(out=5, model="partial", effort="high"), call(out=9, model="final", effort=None),
                  call(out=0, model="less")]
        for order in itertools.permutations(copies):
            conn = store.connect(":memory:")
            self.ingest("laptop", *order, conn=conn)
            row = self.row("calls", "msg_1", conn)
            self.assertEqual((row["model"], row["out_tok"], row["effort"]), ("final", 9, "high"))
            conn.close()


class MirrorTest(StoreCase):
    ORIGINALS = (call("m1"), record("thread", "t1", kind="main"), record("prompt", "p1", text="hi", thread="t1"))
    COPIES = tuple(dict(copy, mirror=FOLDER) for copy in ORIGINALS + (call("only_mirror", thread="t2"),))

    def test_order_of_machines_does_not_matter(self):
        runs = {"laptop": self.COPIES + (call("own"),), "buildbox": self.ORIGINALS, "desk": (call("other"),)}
        dumps = []
        for order in itertools.permutations(runs):
            conn = store.connect(":memory:")
            for machine in order:
                self.ingest(machine, *runs[machine], conn=conn)
            dumps.append(dump(conn))
            conn.close()
        self.assertTrue(all(other == dumps[0] for other in dumps[1:]))
        self.assertEqual(dumps[0]["mirror_alias"], [("laptop:" + FOLDER, "buildbox")])
        machines = {row[1]: row[18] for row in dumps[0]["calls"]}
        self.assertEqual(machines, {"m1": "buildbox", "only_mirror": "buildbox", "own": "laptop", "other": "desk"})

    def test_unmatched_mirror_shows_the_folder(self):
        self.ingest("laptop", *self.COPIES)
        for table, record_id in (("calls", "m1"), ("threads", "t1"), ("prompts", "p1")):
            row = self.row(table, record_id)
            self.assertEqual((row["machine"], row["mirror"]), (SHORT, "laptop:" + FOLDER))

    def test_later_mirror_only_rows_use_the_known_alias(self):
        self.ingest("buildbox", *self.ORIGINALS)
        self.ingest("laptop", *self.COPIES)
        self.ingest("laptop", call("later", mirror=FOLDER))
        self.assertEqual(self.row("calls", "later")["machine"], "buildbox")

    def test_reporter_is_never_the_alias_of_its_own_mirror(self):
        for first, second in ((self.COPIES, self.ORIGINALS), (self.ORIGINALS, self.COPIES),
                              (self.COPIES + self.ORIGINALS, ())):
            conn = store.connect(":memory:")
            self.ingest("laptop", *first, conn=conn)
            self.ingest("laptop", *second, conn=conn)
            self.assertEqual(dump(conn)["mirror_alias"], [])
            self.assertEqual(self.row("calls", "only_mirror", conn)["machine"], SHORT)
            self.assertEqual(self.row("calls", "m1", conn)["machine"], "laptop")
            conn.close()

    def test_folder_belongs_to_the_machine_that_shares_most_of_it(self):
        mine = [call("m{}".format(n)) for n in range(5)]
        runs = {"laptop": [dict(copy, mirror=FOLDER) for copy in mine + [call("only_mirror")]],
                "buildbox": mine, "attic": mine[:1]}
        for order in itertools.permutations(runs):
            conn = store.connect(":memory:")
            for machine in order:
                self.ingest(machine, *runs[machine], conn=conn)
            self.assertEqual(self.row("calls", "only_mirror", conn)["machine"], "buildbox", order)
            conn.close()

    def test_mirror_that_beats_an_empty_original_takes_its_machine(self):
        empty = call("m1", out=0, **{"in": 0, "cr": 0, "cw": 0, "cw1h": 0})
        for pair in ((("buildbox", empty), ("laptop", call("m1", mirror=FOLDER))),
                     (("laptop", call("m1", mirror=FOLDER)), ("buildbox", empty))):
            row = self.merged("calls", *pair)
            self.assertEqual((row["machine"], row["mirror"]), ("buildbox", "laptop:" + FOLDER))


class MachineOrderTest(StoreCase):
    def test_two_machines_with_tied_copies_give_the_same_rows_in_both_orders(self):
        def copies(name):
            other = {"laptop": "low", "buildbox": None}[name]
            return [call("m1", model=name, effort=other, thread=name), call("m2", out=5 if name == "laptop" else 6),
                    record("prompt", "p1", text=name, flags=[] if name == "buildbox" else ["ultra_effort"]),
                    record("thread", "t1", kind="main", title=name, cwd="/home/alex/" + name, stub=0),
                    record("spawn", "s1", status=name), record("run", "r1", name=name),
                    record("event", "e1", type="denial", s=name), call("m3", model=name, mirror=FOLDER),
                    call(name + "_only"), definition(model=name)]

        dumps = []
        with mock.patch("agentledger.store.time.time", return_value=5000.0):
            for order in (("laptop", "buildbox"), ("buildbox", "laptop")):
                conn = store.connect(":memory:")
                self.addCleanup(conn.close)
                for machine in order:
                    self.ingest(machine, *copies(machine), conn=conn)
                for machine in order:
                    self.ingest(machine, *copies(machine), conn=conn)
                dumps.append(dump(conn, store.RECORD_TABLES + ("mirror_alias", "definitions", "meta")))
                self.assertEqual(self.row("calls", "m1", conn)["model"], "buildbox")
                self.assertEqual(self.row("calls", "m1", conn)["effort"], "low")
        self.assertEqual(dumps[0], dumps[1])


class DefinitionTest(StoreCase):
    def at(self, now, machine, *records):
        with mock.patch("agentledger.store.time.time", return_value=now):
            return self.ingest(machine, *records)

    def history(self, columns="since, until, first_seen, last_seen, current", machine="laptop"):
        return [tuple(row) for row in self.conn.execute(
            "SELECT {} FROM definitions WHERE machine = ? ORDER BY id, first_seen".format(columns), (machine,))]

    def test_same_model_and_effort_keep_one_row_also_when_the_file_changes(self):
        result = self.at(1000.0, "laptop", definition(mtime=100.0))
        self.assertEqual((result.counts, result.warnings), ({"definition": 1}, []))
        self.assertEqual(self.history(), [(100.0, None, 1000.0, 1000.0, 1)])
        self.at(2000.0, "laptop", definition(mtime=1500.0, path="/p", scope="s", name="n"))
        self.assertEqual(self.history("since, until, mtime, first_seen, last_seen, current, path, scope, name"),
                         [(100.0, None, 1500.0, 1000.0, 2000.0, 1, "/p", "s", "n")])

    def test_other_model_or_effort_starts_a_new_row_at_the_change_time_of_the_file(self):
        self.at(1000.0, "laptop", definition(mtime=100.0))
        self.at(3000.0, "laptop", definition(mtime=2500.0, model="opus"))
        self.assertEqual(self.history("since, until, first_seen, last_seen, current, model"),
                         [(100.0, 2500.0, 1000.0, 1000.0, 0, "sonnet"), (2500.0, None, 3000.0, 3000.0, 1, "opus")])
        self.at(4000.0, "laptop", definition(mtime=3500.0, model="opus", effort="low"))
        self.assertEqual(self.history("since, until, current, model, effort"), [
            (100.0, 2500.0, 0, "sonnet", "high"), (2500.0, 3500.0, 0, "opus", "high"),
            (3500.0, None, 1, "opus", "low")])

    def test_file_put_back_with_an_old_change_time_starts_when_the_other_row_was_last_seen(self):
        self.at(1000.0, "laptop", definition(mtime=900.0, model="opus"))
        self.at(2000.0, "laptop", definition(mtime=900.0, model="opus"))
        self.at(3000.0, "laptop", definition(mtime=100.0, model="sonnet"))
        self.assertEqual(self.history("since, until, current, model"),
                         [(900.0, 2000.0, 0, "opus"), (2000.0, None, 1, "sonnet")])

    def test_change_time_in_the_future_starts_now(self):
        self.at(1000.0, "laptop", definition(mtime=5000.0))
        self.assertEqual(self.history("since, until, mtime"), [(1000.0, None, 5000.0)])

    def test_unreported_definition_ends_when_last_seen_and_comes_back_after_the_run_that_missed_it(self):
        both = (definition("agent:a"), definition("agent:b"))
        self.at(1000.0, "laptop", *both)
        self.at(1000.0, "buildbox", *both)
        self.at(2000.0, "laptop", definition("agent:a"))
        self.assertEqual(self.history("id, since, until, last_seen, current"),
                         [("agent:a", 100.0, None, 2000.0, 1), ("agent:b", 100.0, 1000.0, 1000.0, 0)])
        self.assertEqual(self.history("id, current", "buildbox"), [("agent:a", 1), ("agent:b", 1)])
        self.at(2500.0, "buildbox", *both)
        self.at(3000.0, "laptop", *both)
        self.assertEqual(self.history("id, since, until, first_seen, current"), [
            ("agent:a", 100.0, None, 1000.0, 1), ("agent:b", 100.0, 1000.0, 1000.0, 0),
            ("agent:b", 2000.0, None, 3000.0, 1)])

    def test_definition_that_a_later_run_sees_first_was_not_in_force_at_the_run_before(self):
        self.at(1000.0, "laptop", definition("agent:a"))
        self.at(2000.0, "laptop", definition("agent:a"), definition("agent:old", mtime=100.0),
                definition("agent:new", mtime=1500.0))
        self.assertEqual(self.history("id, since"), [("agent:a", 100.0), ("agent:new", 1500.0), ("agent:old", 1000.0)])

    def test_two_files_with_one_name_count_as_the_newer_file(self):
        self.at(1000.0, "laptop", definition(mtime=200.0, model="b", path="/new"),
                definition(mtime=100.0, model="a", path="/old"))
        self.assertEqual(self.history("model, path, since"), [("b", "/new", 200.0)])

    def test_same_id_of_two_tools_are_two_definitions(self):
        self.at(1000.0, "laptop", definition("default:main"), definition("default:main", tool="codex", model="gpt-x"))
        self.assertEqual(self.history("tool, model, current"), [("claude", "sonnet", 1), ("codex", "gpt-x", 1)])

    def test_rolled_back_run_changes_nothing(self):
        self.at(1000.0, "laptop", definition("agent:a"), definition("agent:b"))
        before = dump(self.conn, ("definitions",))
        result = store.ingest(self.conn, "laptop", [HELLO, definition("agent:a", model="x"), definition("agent:c")])
        self.assertFalse(result.complete)
        self.assertEqual(dump(self.conn, ("definitions",)), before)

    def test_malformed_definitions_are_skipped_with_a_warning(self):
        result = self.ingest("laptop", definition("agent:good"), definition(id=None), definition(mtime=None),
                             definition(mtime="soon"), definition(model=["x"]), definition(tool=None))
        self.assertEqual(self.history("id"), [("agent:good",)])
        self.assertEqual(result.counts, {"definition": 1})
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("definition: skipped 5", result.warnings[0])


class RunTest(StoreCase):
    RECORDS = (call("a"), call("a", out=3, effort="low"), call("b", mirror=FOLDER),
               record("thread", "t1", kind="main", title="one"), record("thread", "t1", stub=1),
               record("prompt", "p1", flags=["ultra_effort"]), record("spawn", "s1"), record("run", "r1", status="x"),
               record("run", "r1", status="y"), record("event", "e1", type="denial"))

    def test_second_ingest_changes_nothing(self):
        self.ingest("laptop", *self.RECORDS)
        before = dump(self.conn)
        self.ingest("laptop", *self.RECORDS)
        self.assertEqual(dump(self.conn), before)

    def test_derived_columns_survive_a_second_ingest(self):
        self.ingest("laptop", call("a"))
        self.conn.execute("UPDATE calls SET cost = 1.5, root_prompt = 'p1'")
        self.conn.commit()
        self.ingest("laptop", call("a", out=99))
        row = self.row("calls", "a")
        self.assertEqual((row["out_tok"], row["cost"], row["root_prompt"]), (99, 1.5, "p1"))

    def test_incomplete_runs_write_nothing(self):
        def broken():
            yield HELLO
            yield call("new")
            yield BYE
            raise OSError("connection lost")

        self.ingest("laptop", call("a"))
        tables = store.RECORD_TABLES + ("mirror_alias", "files", "meta")
        before = dump(self.conn, tables)
        entry = {"k": "file", "tool": "claude", "path": "/home/alex/a.jsonl"}
        streams = {
            "no bye": [HELLO, call("new"), entry],
            "bye is not last": [HELLO, BYE, call("new")],
            "other schema": [dict(HELLO, schema=2), call("new"), BYE],
            "no hello": [call("new"), BYE],
            "empty": [],
            "exception": broken(),
        }
        for name, records in streams.items():
            with self.subTest(name):
                result = store.ingest(self.conn, "laptop", records)
                self.assertFalse(result.complete)
                self.assertEqual(result.counts, {})
                self.assertTrue(result.warnings)
                self.assertEqual(dump(self.conn, tables), before)
        self.ingest("laptop", call("new"))
        self.assertIsNotNone(self.row("calls", "new"))

    def test_connection_is_left_as_it_was(self):
        for level in (None, "", "IMMEDIATE"):
            self.conn.isolation_level = level
            self.ingest("laptop", call("a"))
            store.ingest(self.conn, "laptop", [HELLO, call("b")])
            self.assertEqual(self.conn.isolation_level, level)
            self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM sqlite_temp_master").fetchone()[0], 0)


class FileStoreTest(unittest.TestCase):
    def test_file_store_is_private_and_commits(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "sub", "ledger.db")
            conn = store.connect(target)
            store.ingest(conn, "laptop", run_of(call("a")))
            other = sqlite3.connect(target)
            self.assertEqual(other.execute("SELECT count(*) FROM calls").fetchone()[0], 1)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            other.close()
            conn.close()

    def test_a_store_that_others_could_read_is_made_private_with_its_side_files(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "ledger.db")
            names = [target, target + "-wal", target + "-shm"]
            first = store.connect(target)
            store.ingest(first, "laptop", run_of(call("a")))
            for name in names:
                self.assertTrue(os.path.exists(name), name)
                os.chmod(name, 0o644)
            second = store.connect(target)
            self.assertEqual([stat.S_IMODE(os.stat(name).st_mode) for name in names], [0o600] * 3)
            second.close()
            first.close()

    def test_a_new_store_is_never_open_to_others(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "ledger.db")
            seen = []
            real, real_chmod = sqlite3.connect, os.chmod

            def connect(*args, **kw):
                seen.append(stat.S_IMODE(os.stat(target).st_mode))
                return real(*args, **kw)

            def chmod(name, mode):  # the mode that the file was made with: a later change leaves a moment open
                seen.append(stat.S_IMODE(os.stat(name).st_mode))
                real_chmod(name, mode)

            mask = os.umask(0)
            try:
                with mock.patch.object(store.sqlite3, "connect", connect), mock.patch.object(store.os, "chmod", chmod):
                    store.connect(target).close()
            finally:
                os.umask(mask)
            self.assertEqual(seen, [0o600, 0o600], "the file must be private from its first moment")

    def test_store_is_not_locked_while_records_arrive(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "ledger.db")
            conn, other = store.connect(target), store.connect(target)
            other.execute("PRAGMA busy_timeout = 0")

            def slow():
                yield HELLO
                yield call("a")
                self.assertTrue(store.ingest(other, "buildbox", run_of(call("b"))).complete)
                yield BYE

            self.assertTrue(store.ingest(conn, "laptop", slow()).complete)
            self.assertEqual(conn.execute("SELECT count(*) FROM calls").fetchone()[0], 2)
            other.close()
            conn.close()

    def test_a_complete_store_is_opened_while_another_connection_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "ledger.db")
            writer = store.connect(target)
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO meta (key, value) VALUES ('demo', '1')")
            real = sqlite3.connect
            with mock.patch.object(store.sqlite3, "connect", lambda name: real(name, timeout=0)):  # do not wait
                reader = store.connect(target)
            self.assertFalse(store.is_demo(reader), "the other connection has not committed")
            writer.commit()
            self.assertTrue(store.is_demo(reader))
            reader.close()
            writer.close()

    def old_store(self, folder, version):
        target = os.path.join(folder, "ledger.db")
        conn = store.connect(target)
        self.assertTrue(store.ingest(conn, "laptop", [HELLO, call("m1", out=5), BYE]).complete)
        conn.execute("DROP TABLE limits")
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema'", (version,))
        conn.commit()
        conn.close()
        return target

    def test_an_old_store_is_upgraded_and_keeps_its_rows(self):
        def tables(conn):
            return {name: [tuple(row) for row in conn.execute("PRAGMA table_info(%s)" % name)]
                    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}

        with tempfile.TemporaryDirectory() as folder:
            conn = store.connect(self.old_store(folder, "1"))
            self.addCleanup(conn.close)
            self.assertEqual(tables(conn), tables(store.connect(":memory:")), "an upgraded store is as a new one")
            self.assertEqual(conn.execute("SELECT id, out_tok FROM calls").fetchall()[0][:], ("m1", 5))
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()[0],
                             str(store.SCHEMA_VERSION))

    def test_an_upgrade_that_fails_changes_nothing(self):
        steps = {1: store._UPGRADES[1] + ("ALTER TABLE nothing ADD COLUMN x",)}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(store, "_UPGRADES", steps):
            target = self.old_store(folder, "1")
            with self.assertRaises(sqlite3.OperationalError):
                store.connect(target)
            conn = sqlite3.connect(target)
            self.addCleanup(conn.close)
            self.assertEqual(conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()[0], "1")
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'limits'").fetchone())

    def test_a_store_of_a_newer_or_unknown_schema_is_refused_and_left_as_it_is(self):
        for version, words in (("999", "from a newer version"), ("0", "unknown schema"), ("x", "unknown schema")):
            with self.subTest(version), tempfile.TemporaryDirectory() as folder:
                target = self.old_store(folder, version)
                with self.assertRaisesRegex(sqlite3.DatabaseError, words):
                    store.connect(target)
                conn = sqlite3.connect(target)
                self.assertEqual(conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()[0], version)
                conn.close()

    def test_old_sqlite_is_refused(self):
        with mock.patch.object(store.sqlite3, "sqlite_version_info", (3, 32, 3)), \
                mock.patch.object(store.sqlite3, "sqlite_version", "3.32.3"):
            with self.assertRaisesRegex(sqlite3.DatabaseError, r"3\.33"):
                store.connect(":memory:")


if __name__ == "__main__":
    unittest.main()
