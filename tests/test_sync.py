import _path  # noqa: F401
import fcntl
import json
import os
import re
import io
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import make_fixtures as fixtures
from agentledger import collector, store, sync
from agentledger.config import Config

FAKE_SSH = """#!/bin/sh
# Stands in for ssh in the tests: runs the command on this machine with another home folder.
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done
shift 2
[ "$1" = "python3" ] && shift
[ -n "$FAKE_SSH_LOG" ] && echo "$*" >> "$FAKE_SSH_LOG"
case "$FAKE_SSH_MODE" in
  fail) echo "ssh: connect to host box port 22: Connection refused" >&2; exit 255 ;;
  noise) echo "Welcome to the box" ;;
  hang) exec sleep 30 ;;
  errors) "$FAKE_PYTHON" -c "$FAKE_SSH_CODE" >&2; exit 255 ;;
esac
unset CLAUDE_CONFIG_DIR CODEX_HOME
HOME="$FAKE_REMOTE_HOME"; export HOME
if [ "$FAKE_SSH_MODE" = "cut" ]; then "$FAKE_PYTHON" "$@" | head -n 3; exit 0; fi
if [ "$FAKE_SSH_MODE" = "trailer" ]; then "$FAKE_PYTHON" "$@"; echo "logout"; exit 0; fi
if [ "$FAKE_SSH_MODE" = "rewrite" ]; then "$FAKE_PYTHON" "$@" | "$FAKE_PYTHON" -c "$FAKE_SSH_CODE"; exit 0; fi
if [ "$FAKE_SSH_MODE" = "badclock" ]; then
  "$FAKE_PYTHON" "$@" | sed -E '1s/"now": *[0-9.eE+-]+/"now": "soon"/'; exit 0
fi
exec "$FAKE_PYTHON" "$@"
"""


# Code for the "rewrite" mode: it changes the records on their way from the remote collector.
REWRITE = """import json, sys
for line in sys.stdin:
    r = json.loads(line)
%s
    sys.stdout.write(json.dumps(r) + "\\n")
"""


def dump(conn):
    """Every stored record row, with the derived columns."""
    tables = store.RECORD_TABLES + ("mirror_alias", "prices")
    return {table: sorted(tuple(row) for row in conn.execute("SELECT * FROM " + table)) for table in tables}


needs_permissions = unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0,
                                    "needs a user without root rights")


def machines_of(conn, table="calls"):
    return {row[0]: row[1] for row in conn.execute("SELECT machine, count(*) FROM %s GROUP BY machine" % table)}


@unittest.skipUnless(os.name == "posix", "needs a POSIX shell")
class SyncCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.remote_home = self.root / "remote"
        self.facts = fixtures.build_home(str(self.remote_home))
        self.empty_home = self.root / "empty"
        self.empty_home.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "ssh"
        fake.write_text(FAKE_SSH, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        env = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""), "FAKE_PYTHON": sys.executable,
               "FAKE_REMOTE_HOME": str(self.remote_home), "FAKE_SSH_MODE": "ok"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_file = self.root / "store" / "ledger.db"
        self.conn = store.connect(self.db_file)
        self.addCleanup(self.conn.close)
        self.local = Config(local_name="laptop")
        self.both = Config(local_name="laptop", machines={"buildbox": "box"})

    def machine(self, name):
        return self.conn.execute("SELECT * FROM machines WHERE name = ?", (name,)).fetchone()

    def mirror_only_home(self):
        """A local home that holds only the copies of a remote machine's sessions."""
        home = self.root / "local"
        source = self.remote_home / ".claude" / "projects" / fixtures.MIRROR
        shutil.copytree(source, home / ".claude" / "projects" / fixtures.MIRROR)
        return home


class LocalSync(SyncCase):
    def test_first_sync_stores_and_derives(self):
        notes = []
        results = sync.sync(self.conn, self.local, home=str(self.remote_home), progress=notes.append)
        self.assertEqual([(r.machine, r.ok, r.status) for r in results], [("laptop", True, "ok")])
        self.assertGreater(results[0].records, 0)
        self.assertIn("laptop: storing", notes)
        calls = self.conn.execute("SELECT count(*), count(cost), count(root_prompt) FROM calls").fetchone()
        self.assertGreater(calls[0], 0)
        self.assertGreater(calls[1], 0, "prices are loaded and costs derived")
        self.assertGreater(calls[2], 0, "root prompts are derived")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM threads WHERE root_thread IS NULL").fetchone()[0], 0)
        row = self.machine("laptop")
        self.assertEqual((row["kind"], row["last_status"], row["collector"]), ("local", "ok", collector.VERSION))
        self.assertIsNotNone(row["last_ok_at"])
        self.assertAlmostEqual(row["remote_now"], time.time(), delta=120)
        self.assertGreater(self.conn.execute("SELECT count(*) FROM files WHERE machine = 'laptop'").fetchone()[0], 0)

    def test_next_sync_reads_only_changed_files_and_changes_no_row(self):
        # The fixture files are new on disk. Without the overlap, the stored position (the start of the read
        # before) is later than the time at which they were written.
        with mock.patch.object(sync, "OVERLAP_SECONDS", 0.0):
            first = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
            before = dump(self.conn)
            second = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
            self.assertTrue(second.ok)
            self.assertEqual(second.records, 0, "the fixture files are older than the stored position")
            self.assertEqual(dump(self.conn), before)
            later = time.time() + 60
            os.utime(self.facts["paths"]["session_1"], (later, later))
            third = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
            self.assertTrue(0 < third.records < first.records)
            self.assertEqual(dump(self.conn), before)

    def test_files_changed_shortly_before_the_stored_position_are_read_again(self):
        first = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
        again = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
        self.assertEqual(again.records, first.records, "the fixture files were written inside the overlap")

    def test_full_sync_reads_everything_again_and_changes_no_row(self):
        first = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
        before = dump(self.conn)
        again = sync.sync(self.conn, self.local, home=str(self.remote_home), full=True)[0]
        self.assertEqual(again.records, first.records)
        self.assertEqual(dump(self.conn), before)

    def test_no_text_setting_reaches_the_collector(self):
        sync.sync(self.conn, Config(local_name="laptop", store_text=False), home=str(self.remote_home))
        prompts = self.conn.execute("SELECT count(*), count(text) FROM prompts").fetchone()
        self.assertGreater(prompts[0], 0)
        self.assertEqual(prompts[1], 0)

    def test_turning_text_off_removes_the_previews_of_earlier_syncs(self):
        sync.sync(self.conn, self.local, home=str(self.remote_home))
        self.assertGreater(self.conn.execute("SELECT count(text) FROM prompts").fetchone()[0], 0)
        sync.sync(self.conn, Config(local_name="laptop", store_text=False), home=str(self.remote_home))
        self.assertEqual(self.conn.execute("SELECT count(text) FROM prompts").fetchone()[0], 0)

    def test_a_new_lock_file_is_private_from_its_first_moment(self):
        name, seen, real = str(self.db_file) + ".lock", [], os.chmod

        def chmod(path, mode):  # the mode that the file was made with
            if str(path).endswith(".lock"):
                seen.append(stat.S_IMODE(os.stat(name).st_mode))
            real(path, mode)

        mask = os.umask(0)
        try:
            with mock.patch.object(sync.os, "chmod", chmod):
                sync.sync(self.conn, self.local, home=str(self.empty_home))
        finally:
            os.umask(mask)
        self.assertEqual(seen[:1], [0o600])

    def test_a_lock_file_that_others_could_read_is_made_private(self):
        name = str(self.db_file) + ".lock"
        with open(name, "w"):
            os.chmod(name, 0o644)
        sync.sync(self.conn, self.local, home=str(self.empty_home))
        self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600)

    def test_another_collector_version_reads_everything_again(self):
        first = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
        self.conn.execute("UPDATE machines SET collector = '0.0.1'")
        self.conn.commit()
        again = sync.sync(self.conn, self.local, home=str(self.remote_home))[0]
        self.assertEqual(again.records, first.records)

    def test_a_running_sync_blocks_a_second_one(self):
        with open(str(self.db_file) + ".lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            results = sync.sync(self.conn, self.both, home=str(self.remote_home))
        self.assertEqual([(r.machine, r.ok) for r in results], [("laptop", False), ("buildbox", False)])
        self.assertTrue(all(r.status.startswith("busy") for r in results))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM calls").fetchone()[0], 0)
        self.assertTrue(sync.sync(self.conn, self.local, home=str(self.remote_home))[0].ok)

    def test_unknown_machine_is_an_error(self):
        with self.assertRaises(ValueError):
            sync.sync(self.conn, self.both, only=["nowhere"], home=str(self.empty_home))

    def test_local_name_must_not_be_a_remote(self):
        with self.assertRaises(ValueError):
            sync.sync(self.conn, Config(local_name="buildbox", machines={"buildbox": "box"}), home=str(self.empty_home))

    def test_a_machine_that_left_the_config_leaves_the_machines_table_but_keeps_its_records(self):
        sync.sync(self.conn, self.both, home=str(self.empty_home))
        calls = self.conn.execute("SELECT count(*) FROM calls").fetchone()[0]
        self.assertGreater(calls, 0)
        sync.sync(self.conn, self.local, home=str(self.empty_home))
        self.assertIsNone(self.machine("buildbox"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM calls").fetchone()[0], calls)


class Safeguards(SyncCase):
    def stored(self, columns="count(*)"):
        return tuple(self.conn.execute("SELECT %s FROM calls" % columns).fetchone())

    def test_a_price_that_cannot_be_used_stops_the_sync_before_anything_is_stored(self):
        bad = Config(local_name="laptop", prices={"mystery-": {"output": 2.0}})
        with self.assertRaisesRegex(ValueError, "mystery-.*needs input"):
            sync.sync(self.conn, bad, home=str(self.remote_home))
        self.assertEqual(self.stored(), (0,))
        self.assertIsNone(self.machine("laptop"))
        self.assertFalse(sync.unfinished(self.conn))

    def test_a_demo_store_is_never_synced(self):
        self.assertFalse(store.is_demo(self.conn))
        self.conn.execute("INSERT INTO meta (key, value) VALUES ('demo', '1')")
        self.conn.commit()
        self.assertTrue(store.is_demo(self.conn))
        with self.assertRaisesRegex(ValueError, "demo"):
            sync.sync(self.conn, self.local, home=str(self.remote_home))
        self.assertEqual(self.stored(), (0,))

    def test_a_sync_that_stops_after_storing_is_marked_until_the_next_one_ends(self):
        with mock.patch("agentledger.derive.derive", side_effect=RuntimeError("stopped")):
            with self.assertRaises(RuntimeError):
                sync.sync(self.conn, self.local, home=str(self.remote_home))
        self.conn.rollback()
        self.assertTrue(sync.unfinished(self.conn))
        calls, priced = self.stored("count(*), count(cost)")
        self.assertGreater(calls, 0)
        self.assertEqual(priced, 0, "the records are stored and their costs are not derived")
        sync.sync(self.conn, self.local, home=str(self.remote_home))
        self.assertFalse(sync.unfinished(self.conn))
        self.assertGreater(self.stored("count(cost)")[0], 0)

    def test_a_busy_store_is_not_marked_unfinished(self):
        with open(str(self.db_file) + ".lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with sync.lock(self.conn) as free:
                self.assertFalse(free)
            sync.sync(self.conn, self.local, home=str(self.remote_home))
        self.assertFalse(sync.unfinished(self.conn))
        with sync.lock(self.conn) as free:
            self.assertTrue(free)

    def test_stale_machines_are_those_without_a_recent_try(self):
        self.assertEqual(sync.stale_machines(self.conn, self.both, 600), ["laptop", "buildbox"])
        sync.sync(self.conn, self.both, only=["laptop"], home=str(self.empty_home))
        self.assertEqual(sync.stale_machines(self.conn, self.both, 600), ["buildbox"])
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "fail"}):
            sync.sync(self.conn, self.both, only=["buildbox"], home=str(self.empty_home))
        self.assertEqual(sync.stale_machines(self.conn, self.both, 600), [], "a try that failed is a try")
        self.conn.execute("UPDATE machines SET last_try_at = last_try_at - 601 WHERE name = 'buildbox'")
        self.assertEqual(sync.stale_machines(self.conn, self.both, 600), ["buildbox"])


class FullRead(SyncCase):
    """The file-time limit does not show every file that arrives, so every file is read again now and then."""

    def age_last_full_read(self, days):
        self.conn.execute("UPDATE machines SET last_full_at = last_full_at - ?", (days * 86400.0,))
        self.conn.commit()

    def sync_local(self, cfg=None, **options):
        return sync.sync(self.conn, cfg or self.local, home=str(self.remote_home), **options)[0]

    def test_every_file_is_read_again_when_the_last_such_read_is_old(self):
        with mock.patch.object(sync, "OVERLAP_SECONDS", 0.0):
            first = self.sync_local()
            read_at = self.machine("laptop")["last_full_at"]
            self.assertAlmostEqual(read_at, time.time(), delta=120)
            before = dump(self.conn)
            self.assertEqual(self.sync_local().records, 0)
            self.assertEqual(self.machine("laptop")["last_full_at"], read_at, "only the changed files were read")
            self.age_last_full_read(0.9)
            self.assertEqual(self.sync_local().records, 0, "not yet a day")
            self.age_last_full_read(0.2)
            self.assertEqual(self.sync_local().records, first.records)
            self.assertAlmostEqual(self.machine("laptop")["last_full_at"], time.time(), delta=120)
            self.assertEqual(dump(self.conn), before)

    def test_the_setting_gives_the_days_and_zero_turns_it_off(self):
        with mock.patch.object(sync, "OVERLAP_SECONDS", 0.0):
            first = self.sync_local()
            self.age_last_full_read(2.5)
            self.assertEqual(self.sync_local(Config(local_name="laptop", full_read_days=0)).records, 0)
            self.assertEqual(self.sync_local(Config(local_name="laptop", full_read_days=3)).records, 0)
            self.assertEqual(self.sync_local(Config(local_name="laptop", full_read_days=2)).records, first.records)

    def test_a_first_read_with_a_day_limit_keeps_its_limit(self):
        self.sync_local(days=1)
        row = self.machine("laptop")
        self.assertIsNone(row["last_full_at"])
        later = time.time() + 90 * 86400
        self.assertEqual(sync._since(self.conn, "laptop", False, None, later, collector.VERSION, 1),
                         row["remote_now"] - sync.OVERLAP_SECONDS)
        self.sync_local(full=True)
        self.assertIsNotNone(self.machine("laptop")["last_full_at"])
        self.assertEqual(sync._since(self.conn, "laptop", False, None, later, collector.VERSION, 1), 0.0)

    def test_a_day_limit_never_skips_what_is_new_since_the_last_read(self):
        self.sync_local()
        now = time.time()
        self.conn.execute("UPDATE machines SET remote_now = ?, last_full_at = ?", (now - 3 * 86400, now - 5 * 86400))
        self.conn.commit()
        position = now - 3 * 86400 - sync.OVERLAP_SECONDS

        def since(days, version=collector.VERSION, full=False):
            return sync._since(self.conn, "laptop", full, days, now, version, 1)

        self.assertEqual(since(1), position, "a read of every file is due, and one day would skip two days")
        self.assertEqual(since(1, "0.0.1"), position, "another collector version")
        self.assertEqual(since(10), now - 10 * 86400)
        self.assertEqual(since(None), 0.0)
        self.assertEqual(since(1, full=True), now - 86400, "the user asked for this limit")

    def test_a_clock_that_went_back_is_named_and_the_next_sync_reads_every_file(self):
        first = self.sync_local()
        self.conn.execute("UPDATE machines SET remote_now = remote_now + 7200")
        self.conn.commit()
        back = self.sync_local()
        self.assertEqual((back.ok, back.records), (True, 0))
        self.assertEqual(back.notes, ["the clock of this machine went back: the next sync reads every file again"])
        self.assertIsNone(self.machine("laptop")["remote_now"])
        again = self.sync_local()
        self.assertEqual((again.records, again.notes), (first.records, []))
        self.assertIsNotNone(self.machine("laptop")["remote_now"])


class Notes(SyncCase):
    """A sync that is complete says what it could not read."""

    def stored_notes(self, name="laptop"):
        return json.loads(self.machine(name)["notes"])

    def sync_local(self, **options):
        return sync.sync(self.conn, self.local, home=str(self.remote_home), **options)[0]

    def test_nothing_unread_gives_no_note(self):
        self.assertEqual(self.sync_local().notes, [])
        self.assertEqual(self.stored_notes(), [])

    @needs_permissions
    def test_a_file_that_cannot_be_read_is_named_until_a_read_of_every_file_does_not_find_it(self):
        path = self.facts["paths"]["session_2"]
        os.chmod(path, 0)
        with mock.patch.object(sync, "OVERLAP_SECONDS", 0.0):
            first = self.sync_local()
            self.assertTrue(first.ok)
            self.assertEqual(first.notes, ["1 file not read: PermissionError"])
            self.assertEqual(self.stored_notes(), first.notes)
            again = self.sync_local()
            self.assertEqual((again.records, again.notes), (0, first.notes), "not read again, so still unread")
            os.remove(path)
            self.assertEqual(self.sync_local().notes, first.notes, "a read of the changed files does not miss it")
            self.assertEqual(self.sync_local(full=True).notes, [])
            self.assertEqual(self.stored_notes(), [])

    @needs_permissions
    def test_a_folder_that_cannot_be_read_is_named(self):
        folder = self.remote_home / ".claude" / "projects" / fixtures.PROJECT
        os.chmod(folder, 0)
        self.addCleanup(os.chmod, folder, 0o700)
        result = self.sync_local()
        self.assertTrue(result.ok)
        self.assertEqual(len(result.notes), 1, result.notes)
        self.assertRegex(result.notes[0], r"^folder not read: .*%s \(PermissionError\)$" % re.escape(fixtures.PROJECT))
        self.assertEqual(self.stored_notes(), result.notes)

    def test_a_long_list_is_cut_and_says_so(self):
        result = mock.Mock(bye={"warnings": ["folder not read: /p%d" % n for n in range(30)] + [7]}, warnings=["x"])
        notes = sync._notes(self.conn, "laptop", result, None)
        self.assertEqual(len(notes), sync.MAX_NOTES + 1)
        self.assertEqual((notes[0], notes[-1]), ("folder not read: /p0", "and 11 more"))

    def test_a_failed_sync_keeps_the_notes_of_the_last_complete_one(self):
        both = Config(local_name="laptop", machines={"buildbox": "box"})
        sync.sync(self.conn, both, home=str(self.empty_home))
        self.conn.execute("UPDATE machines SET notes = '[\"kept\"]' WHERE name = 'buildbox'")
        self.conn.commit()
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "fail"}):
            failed = sync.sync(self.conn, both, only=["buildbox"])[0]
        self.assertEqual((failed.ok, failed.notes), (False, []))
        self.assertEqual(self.stored_notes("buildbox"), ["kept"])


class RemoteSync(SyncCase):
    def test_remote_is_read_through_stdin_and_named_by_the_config(self):
        results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertEqual([(r.machine, r.ok, r.status) for r in results],
                         [("laptop", True, "ok"), ("buildbox", True, "ok")])
        self.assertEqual(results[0].records, 0)
        self.assertGreater(results[1].records, 0)
        self.assertEqual(set(machines_of(self.conn)), {"buildbox"})
        row = self.machine("buildbox")
        self.assertEqual((row["kind"], row["target"], row["last_status"]), ("ssh", "box", "ok"))
        self.assertEqual(row["py"], "%d.%d.%d" % sys.version_info[:3])

    def test_days_limit_the_first_read_and_later_reads_start_at_the_stored_position(self):
        log = self.root / "ssh.log"
        with mock.patch.dict(os.environ, {"FAKE_SSH_LOG": str(log)}):
            started = time.time()
            sync.sync(self.conn, self.both, only=["buildbox"], days=1)
            position = self.machine("buildbox")["remote_now"]
            sync.sync(self.conn, self.both, only=["buildbox"], days=1)
            sync.sync(self.conn, self.both, only=["buildbox"], full=True)
        asked = [float(line.split("--since ")[1].split()[0]) for line in log.read_text().splitlines()]
        self.assertAlmostEqual(asked[0], started - 86400, delta=60)
        self.assertEqual(asked[1:], [position - sync.OVERLAP_SECONDS, 0.0])

    def test_only_limits_the_run(self):
        results = sync.sync(self.conn, self.both, only=["buildbox"], home=str(self.remote_home))
        self.assertEqual([r.machine for r in results], ["buildbox"])
        self.assertIsNone(self.machine("laptop")["last_try_at"])

    def test_local_and_remote_give_the_same_rows(self):
        sync.sync(self.conn, self.both, home=str(self.empty_home))
        remote = dump(self.conn)
        other = store.connect(self.root / "other.db")
        self.addCleanup(other.close)
        sync.sync(other, Config(local_name="buildbox"), home=str(self.remote_home))
        self.assertEqual(dump(other), remote)

    def test_copies_on_the_hub_take_the_name_of_the_machine_that_has_the_originals(self):
        home = self.mirror_only_home()
        sync.sync(self.conn, self.both, only=["laptop"], home=str(home))
        early = machines_of(self.conn)
        self.assertEqual(len(early), 1)
        placeholder = next(iter(early))
        self.assertTrue(placeholder.startswith("mirror:"), placeholder)
        sync.sync(self.conn, self.both, home=str(home), full=True)
        self.assertEqual(set(machines_of(self.conn)), {"buildbox"})
        self.assertEqual(set(machines_of(self.conn, "threads")), {"buildbox"})
        together = dump(self.conn)
        other = store.connect(self.root / "other.db")
        self.addCleanup(other.close)
        sync.sync(other, self.both, only=["buildbox"], home=str(home))
        alone = dump(other)
        for table in store.RECORD_TABLES:
            self.assertEqual(together[table], alone[table], table + ": the copies add nothing to the originals")

    def test_another_target_under_the_same_name_is_read_from_the_start(self):
        moved = Config(local_name="laptop", machines={"buildbox": "otherbox"})
        with mock.patch.object(sync, "OVERLAP_SECONDS", 0.0):
            first = sync.sync(self.conn, self.both, home=str(self.empty_home))[1]
            self.assertEqual(sync.sync(self.conn, self.both, home=str(self.empty_home))[1].records, 0)
            self.assertEqual(sync.stale_machines(self.conn, self.both, 3600), [])
            self.assertEqual(sync.stale_machines(self.conn, moved, 3600), ["buildbox"])
            again = sync.sync(self.conn, moved, home=str(self.empty_home))[1]
        self.assertEqual(again.records, first.records)
        self.assertEqual(self.machine("buildbox")["target"], "otherbox")
        self.assertEqual(sync.stale_machines(self.conn, moved, 3600), [])

    def test_the_ssh_command_turns_forwarding_off(self):
        argv, _ = sync._command(sync._Machine("buildbox", "ssh", "box"), 0.0, True, None)
        options = argv[1:argv.index("--")]
        for wanted in (["-a"], ["-x"], ["-T"], ["-o", "BatchMode=yes"], ["-o", "ClearAllForwardings=yes"],
                       ["-o", "PermitLocalCommand=no"]):
            self.assertTrue(any(options[at:at + len(wanted)] == wanted for at in range(len(options))), wanted)

    def test_unreachable_remote_keeps_the_rest(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "fail"}):
            results = sync.sync(self.conn, self.both, home=str(self.remote_home))
        self.assertEqual((results[0].machine, results[0].ok), ("laptop", True))
        self.assertFalse(results[1].ok)
        self.assertTrue(results[1].status.startswith("unreachable"), results[1].status)
        self.assertIn("Connection refused", results[1].status)
        row = self.machine("buildbox")
        self.assertIsNone(row["last_ok_at"])
        self.assertIsNotNone(row["last_try_at"])
        self.assertTrue(row["last_status"].startswith("unreachable"))
        self.assertEqual(set(machines_of(self.conn)), {"laptop"})

    def test_failure_keeps_the_stored_position_of_the_last_good_read(self):
        sync.sync(self.conn, self.both, home=str(self.empty_home))
        good = self.machine("buildbox")
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "fail"}):
            sync.sync(self.conn, self.both, home=str(self.empty_home))
        row = self.machine("buildbox")
        self.assertEqual((row["remote_now"], row["last_ok_at"]), (good["remote_now"], good["last_ok_at"]))
        self.assertGreater(row["last_try_at"], good["last_try_at"])

    def test_text_from_a_shell_profile_before_the_records_is_skipped(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "noise"}):
            results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertTrue(results[1].ok, results[1].status)
        self.assertGreater(results[1].records, 0)

    def test_text_after_the_last_record_is_not_read(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "trailer"}):
            results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertTrue(results[1].ok, results[1].status)
        self.assertGreater(results[1].records, 0)

    def test_a_clock_value_of_the_wrong_type_gives_a_full_read_next_time(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "badclock"}):
            results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertTrue(results[1].ok, results[1].status)
        self.assertIsNone(self.machine("buildbox")["remote_now"])
        before = dump(self.conn)
        results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertTrue(results[1].ok, results[1].status)
        self.assertGreater(results[1].records, 0)
        self.assertIsNotNone(self.machine("buildbox")["remote_now"])
        self.assertEqual(dump(self.conn), before)

    def test_cut_transfer_stores_nothing(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "cut"}):
            results = sync.sync(self.conn, self.both, home=str(self.empty_home))
        self.assertFalse(results[1].ok)
        self.assertTrue(results[1].status.startswith("incomplete transfer"), results[1].status)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM calls").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM threads").fetchone()[0], 0)
        self.assertIsNone(self.machine("buildbox")["remote_now"])

    def test_missing_ssh_program_is_reported(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.empty_home)}):
            results = sync.sync(self.conn, self.both, only=["buildbox"], home=str(self.empty_home))
        self.assertFalse(results[0].ok)
        self.assertTrue(results[0].status.startswith("cannot start"), results[0].status)

    def test_check_machine(self):
        self.assertEqual(sync.check_machine(self.both, "laptop")[0], True)
        ok, detail = sync.check_machine(self.both, "buildbox")
        self.assertTrue(ok, detail)
        self.assertTrue(detail.startswith("Python 3"), detail)
        self.assertEqual(sync.check_machine(self.both, "nowhere"), (False, "not configured"))
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "fail"}):
            ok, detail = sync.check_machine(self.both, "buildbox")
        self.assertFalse(ok)
        self.assertTrue(detail.startswith("unreachable"), detail)


class HostileRemote(SyncCase):
    """A remote machine decides what its records say. None of it may stop the sync or the other machines."""

    def remote(self, mode, code=""):
        return mock.patch.dict(os.environ, {"FAKE_SSH_MODE": mode, "FAKE_SSH_CODE": code})

    def sync_both(self):
        return sync.sync(self.conn, self.both, home=str(self.empty_home))

    def test_a_clock_value_that_no_clock_gives_is_not_stored(self):
        with self.remote("rewrite", REWRITE % '    if r.get("k") == "hello": r["now"] = 10 ** 400'):
            results = self.sync_both()
        self.assertTrue(results[1].ok, results[1].status)
        self.assertGreater(results[1].records, 0)
        self.assertIsNone(self.machine("buildbox")["remote_now"])
        for value in (2e11, -1, float("inf"), float("nan"), 10 ** 400, True, "1", None):
            self.assertIsNone(sync._clock(value), value)
        self.assertEqual(sync._clock(1.7e9), 1.7e9)

    def test_half_of_a_character_pair_in_remote_text_can_be_stored_and_printed(self):
        code = REWRITE % ('    if r.get("k") == "hello": r["collector"], r["py"] = "\\ud800x", "3\\udfff"\n'
                          '    if r.get("k") == "bye": r["warnings"] = ["folder not read: /home/alex/\\ud800"]')
        with self.remote("rewrite", code):
            results = self.sync_both()
        self.assertTrue(results[1].ok, results[1].status)
        row = self.machine("buildbox")
        self.assertEqual(json.loads(row["notes"]), results[1].notes)
        self.assertEqual(len(results[1].notes), 1)
        (row["collector"] + row["py"] + "".join(results[1].notes)).encode("utf-8")  # raises for half a pair

    def test_too_much_output_ends_the_run_and_stores_nothing_of_it(self):
        with mock.patch.object(sync, "MAX_SPOOL_BYTES", 2000):
            results = self.sync_both()
        self.assertTrue(results[0].ok, results[0].status)
        self.assertEqual((results[1].ok, results[1].status), (False, "stopped: the collector sent more than 0 MB"))
        self.assertEqual(self.machine("buildbox")["last_status"], results[1].status)
        self.assertEqual(machines_of(self.conn), {})
        self.assertFalse(sync.unfinished(self.conn))

    def test_a_line_without_end_fails_the_transfer(self):
        with mock.patch.object(sync, "MAX_LINE_CHARS", 50):
            results = self.sync_both()
        self.assertFalse(results[1].ok)
        self.assertIn("a line has more than 50 characters", results[1].status)
        self.assertEqual(machines_of(self.conn), {})

    def test_error_output_without_end_does_not_block_and_only_its_end_is_kept(self):
        code = 'import sys\nfor n in range(30000): print("x" * 99)\nprint("ssh: the last line")'
        with self.remote("errors", code), mock.patch.object(sync, "_ERROR_TAIL_BYTES", 1000):
            results = self.sync_both()
        self.assertEqual(results[1].status, "unreachable: ssh: the last line")
        tail = sync._Tail(io.BytesIO(b"x" * 99 + b"\n" + b"y" * 5000 + b"\nthe end\n"), 100)
        self.assertEqual((len(tail.text()), tail.text()[-8:]), (100, "the end\n"))

    def test_records_that_cannot_be_stored_do_not_stop_the_other_machines(self):
        real = store.ingest

        def ingest(conn, machine, records):
            if machine == "buildbox":
                raise RuntimeError("no room\nleft")
            return real(conn, machine, records)

        with mock.patch.object(store, "ingest", ingest):
            results = sync.sync(self.conn, self.both, home=str(self.remote_home))
        self.assertTrue(results[0].ok, results[0].status)
        self.assertEqual((results[1].ok, results[1].status), (False, "failed: RuntimeError: no room left"))
        self.assertEqual(self.machine("buildbox")["last_status"], "failed: RuntimeError: no room left")
        self.assertFalse(sync.unfinished(self.conn))
        self.assertGreater(self.conn.execute("SELECT count(*) FROM calls WHERE cost IS NOT NULL").fetchone()[0], 0)

    def test_machine_names_that_differ_only_in_case_are_read_apart(self):
        cfg = Config(local_name="laptop", machines={"box": "box", "Box": "box"})
        results = sync.sync(self.conn, cfg, home=str(self.empty_home))
        self.assertEqual([(result.machine, result.status) for result in results],
                         [("laptop", "ok"), ("Box", "ok"), ("box", "ok")])
        self.assertEqual(results[1].records, results[2].records)
        self.assertGreater(results[1].records, 0)

    @unittest.skipUnless(hasattr(signal, "pthread_kill"), "needs pthread_kill")
    def test_ctrl_c_ends_the_collectors_and_does_not_wait_for_them(self):
        log = self.root / "ssh.log"

        def interrupt():
            deadline = time.time() + 20
            while not log.exists() and time.time() < deadline:
                time.sleep(0.05)
            if log.exists():  # the collector of the remote machine runs: the main thread waits for it now
                time.sleep(0.3)
                signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        started = time.time()
        with self.remote("hang"), mock.patch.dict(os.environ, {"FAKE_SSH_LOG": str(log)}):
            threading.Thread(target=interrupt, daemon=True).start()
            with self.assertRaises(KeyboardInterrupt):
                self.sync_both()
        self.assertLess(time.time() - started, 15, "the sync waited for a collector that hangs")


class Records(unittest.TestCase):
    def spool(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "spool.jsonl"
        path.write_text(text, encoding="utf-8")
        return path

    def test_leading_text_is_skipped_until_hello(self):
        path = self.spool('motd\n{"not": "hello"}\n[1]\n\n{"k":"hello","schema":1}\n{"k":"call","id":"a"}\n')
        self.assertEqual([r["k"] for r in sync._records(path)], ["hello", "call"])

    def test_damaged_line_after_hello_fails(self):
        path = self.spool('{"k":"hello","schema":1}\n{"k":"call","id":"a"}\n{"k":"ca\n')
        with self.assertRaises(ValueError):
            list(sync._records(path))

    def test_a_line_that_is_too_long_fails(self):
        path = self.spool('{"k":"hello","schema":1}\n{"k":"call","id":"' + "a" * 200 + '"}\n')
        with mock.patch.object(sync, "MAX_LINE_CHARS", 100), self.assertRaisesRegex(ValueError, "more than 100"):
            list(sync._records(path))
        self.assertEqual(len(list(sync._records(path))), 2)

    def test_no_hello_gives_nothing(self):
        self.assertEqual(list(sync._records(self.spool("bash: python3: command not found\n"))), [])


if __name__ == "__main__":
    unittest.main()
