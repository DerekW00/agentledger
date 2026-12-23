import _path  # noqa: F401
import stat
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from agentledger import config


class LoadTest(unittest.TestCase):
    def load(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "config.ini"
        path.write_text(text, encoding="utf-8")
        return config.load(path)

    def test_missing_file_gives_the_defaults(self):
        with mock.patch.object(config, "default_name", return_value="laptop"):
            cfg = config.load(Path(tempfile.gettempdir()) / "no-such-folder" / "config.ini")
        self.assertEqual(cfg, config.Config(local_name="laptop"))
        self.assertEqual((cfg.store_text, cfg.auto_sync_minutes, cfg.full_read_days, cfg.machines, cfg.prices),
                         (True, 10, 1, {}, {}))

    def test_values_of_the_main_section(self):
        cfg = self.load("[agentledger]\nlocal_name = desk\nstore_text = no\nauto_sync_minutes = 3\n"
                        "full_read_days = 7\n")
        self.assertEqual((cfg.local_name, cfg.store_text, cfg.auto_sync_minutes, cfg.full_read_days),
                         ("desk", False, 3, 7))

    def test_a_whole_number_that_cannot_be_read_gives_the_default(self):
        cfg = self.load("[agentledger]\nlocal_name = desk\nauto_sync_minutes = soon\nfull_read_days = 1.5\n")
        self.assertEqual((cfg.auto_sync_minutes, cfg.full_read_days), (10, 1))

    def test_tools_are_asked_for_plan_readings_only_when_the_config_says_so(self):
        for text, wanted in (("", (0, 0)), ("claude_plan_minutes = 30", (30, 0)),
                             ("antigravity_plan_minutes = 9", (0, 9))):
            cfg = self.load("[agentledger]\n" + text + "\n")
            self.assertEqual((cfg.claude_plan_minutes, cfg.antigravity_plan_minutes), wanted)

    def test_notifications_are_off_unless_the_config_says_yes(self):
        for text, wanted in (("", False), ("plan_notifications = yes", True), ("plan_notifications = maybe", False)):
            self.assertIs(self.load("[agentledger]\n" + text + "\n").plan_notifications, wanted)

    def test_full_read_days_below_zero_is_off(self):
        self.assertEqual(self.load("[agentledger]\nlocal_name = desk\nfull_read_days = -2\n").full_read_days, 0)

    def test_machines_and_prices(self):
        cfg = self.load("[agentledger]\nlocal_name = desk\n[machine:buildbox]\nssh = alex@buildbox\n"
                        "[price:m-]\ninput = 1\noutput = 2.5\n")
        self.assertEqual((cfg.machines, cfg.prices),
                         ({"buildbox": "alex@buildbox"}, {"m-": {"input": 1.0, "output": 2.5}}))


class WriteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "conf" / "config.ini"

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_the_config_is_written_for_the_user_only(self):
        config.add_machine("buildbox", "alex@buildbox", self.file)
        self.assertEqual((self.mode(self.file), self.mode(self.file.parent)), (0o600, 0o700))
        self.assertEqual(config.load(self.file).machines, {"buildbox": "alex@buildbox"})

    def test_a_config_that_others_could_read_is_made_private_at_the_next_change(self):
        self.file.parent.mkdir()
        self.file.write_text("[agentledger]\nlocal_name = desk\n", encoding="utf-8")
        self.file.chmod(0o644)
        config.set_price("model-a", {"input": 1, "output": 2}, self.file)
        self.assertEqual(self.mode(self.file), 0o600)
        cfg = config.load(self.file)
        self.assertEqual((cfg.local_name, cfg.prices), ("desk", {"model-a": {"input": 1.0, "output": 2.0}}))

    def test_a_machine_name_ends_with_its_last_character(self):
        for name in ("box\n", "box\r\n", "\nbox", "box\n[agentledger]", "box "):
            with self.subTest(repr(name)), self.assertRaises(ValueError):
                config.add_machine(name, "host", self.file)
        self.assertFalse(self.file.exists())


class DefaultNameTest(unittest.TestCase):
    def name(self, platform, output=b"", returncode=0, error=None):
        done = subprocess.CompletedProcess([], returncode, output)
        with mock.patch.object(config, "sys", types.SimpleNamespace(platform=platform)), \
                mock.patch.object(config.socket, "gethostname", return_value="host-17.example.net"), \
                mock.patch.object(config.subprocess, "run", side_effect=error, return_value=done) as run:
            return config.default_name(), run.call_count

    def test_macos_takes_the_name_that_the_user_gave_the_computer(self):
        self.assertEqual(self.name("darwin", b"Alexs-Laptop\n"), ("Alexs-Laptop", 1))

    def test_macos_falls_back_to_the_host_name(self):
        cases = ({"output": b""}, {"output": b"two words\n"}, {"output": b"Alexs-Laptop\n", "returncode": 1},
                 {"error": OSError("no scutil")}, {"error": subprocess.TimeoutExpired("scutil", 5)})
        for case in cases:
            self.assertEqual(self.name("darwin", **case), ("host-17", 1), case)

    def test_other_systems_take_the_first_part_of_the_host_name(self):
        self.assertEqual(self.name("linux"), ("host-17", 0))

    def test_the_config_file_wins(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "config.ini"
        path.write_text("[agentledger]\nlocal_name = desk\n", encoding="utf-8")
        with mock.patch.object(config, "default_name", side_effect=AssertionError("not asked")):
            self.assertEqual(config.load(path).local_name, "desk")


if __name__ == "__main__":
    unittest.main()
