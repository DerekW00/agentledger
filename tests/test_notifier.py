"""The app that shows a notification: made once, and the texts never reach its script."""
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
from agentledger import notifier

PAGE = "http://127.0.0.1:1/#plan"


class NotifierTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        patcher = mock.patch.dict(os.environ, {"AGENTLEDGER_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.commands = []
        self.real = subprocess.run

    def show(self, title="a", words="b", page=PAGE):
        def run(command, **options):
            self.commands.append(command)
            return None if command[0] == "/usr/bin/open" else self.real(command, **options)
        with mock.patch.object(notifier.subprocess, "run", run):
            return notifier.show(title, words, page)

    def test_another_system_shows_nothing(self):
        with mock.patch.object(notifier.sys, "platform", "linux"):
            self.assertFalse(self.show())
        self.assertEqual(self.commands, [])

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS")
    def test_the_app_is_made_once_and_again_for_another_page(self):
        self.assertTrue(self.show('a" & quit\0', "c\x1b"))
        app = self.home / notifier.APP_NAME
        self.assertEqual(self.commands[-1][-3:], ("--args", 'a" & quit', "c"))
        self.assertNotIn("quit", " ".join(part for command in self.commands[:-1] for part in command))
        self.assertEqual(self.real(["/usr/bin/codesign", "--verify", "--strict", str(app)]).returncode, 0)
        info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], notifier.BUNDLE_ID)
        self.assertEqual([key for key in info if key.endswith("UsageDescription")], [])

        self.commands.clear()
        self.show()
        self.assertEqual([command[0] for command in self.commands], ["/usr/bin/open"])
        self.show(page="http://127.0.0.1:2/#plan")
        self.assertIn("127.0.0.1:2/", notifier._source_of(app))
        self.assertEqual([path.name for path in self.home.iterdir()], [notifier.APP_NAME])

    @unittest.skipUnless(sys.platform == "darwin", "needs macOS")
    def test_a_failure_is_an_error_and_leaves_no_app(self):
        with mock.patch.object(notifier, "_SOURCE", "this is no script ("):
            self.assertRaises(subprocess.CalledProcessError, self.show)
        self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
