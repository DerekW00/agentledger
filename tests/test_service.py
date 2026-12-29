import _path  # noqa: F401

import os
import plistlib
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentledger import service

PRINTED = """gui/501/agentledger.dashboard = {
	active count = 1
	path = /home/alex/x.plist
	state = running

	pid = 4242
	endpoints = {
		"x" = {
			state = active
		}
	}
}
"""


class Launchctl:
    """Stands in for ``subprocess.run``: keeps the calls, and answers as launchctl does."""

    def __init__(self, loaded=False, printed=PRINTED, bootstrap_error=None):
        self.loaded = loaded
        self.printed = printed
        self.bootstrap_error = bootstrap_error
        self.calls = []

    def __call__(self, argv, **_options):
        self.calls.append(argv)
        action = argv[1]
        code, out, err = 0, "", ""
        if action == "bootstrap" and self.bootstrap_error:
            code, err = 5, self.bootstrap_error
        elif action == "bootstrap":
            self.loaded = True
        elif not self.loaded:
            code, err = 113, "Could not find service"
        elif action == "bootout":
            self.loaded = False
        else:
            out = self.printed
        return subprocess.CompletedProcess(argv, code, out, err)

    def actions(self):
        return [argv[1] for argv in self.calls]


class ServiceCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.agents = self.root / "LaunchAgents"
        self.file = self.agents / "agentledger.dashboard.plist"
        for patcher in (mock.patch.dict(os.environ, {"AGENTLEDGER_HOME": str(self.root / "data")}),
                        mock.patch("agentledger.service.sys.platform", "darwin")):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in service.FOLDER_VARIABLES:
            if name != "AGENTLEDGER_HOME":
                os.environ.pop(name, None)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]

    def install(self, run, port=None):
        return service.install(port or self.port, agents_dir=self.agents, run=run)


class PlistTest(ServiceCase):
    def test_installed_file(self):
        self.assertEqual(self.install(Launchctl()), self.file)
        log = str(self.root / "data" / "serve.log")
        self.assertEqual(plistlib.loads(self.file.read_bytes()), {
            "Label": "agentledger.dashboard",
            "ProgramArguments": [sys.executable, "-m", "agentledger", "serve", "--no-open", "--port", str(self.port)],
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
            "ProcessType": "Interactive", "StandardOutPath": log, "StandardErrorPath": log,
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                     "AGENTLEDGER_HOME": str(self.root / "data")}})
        self.assertTrue((self.root / "data").is_dir(), "launchd does not make the folder of the log file")
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)

    def test_job_gets_only_the_folder_variables_that_are_set(self):
        given = {"XDG_DATA_HOME": str(self.root / "share"), "CODEX_HOME": "relative/codex", "CLAUDE_CONFIG_DIR": "",
                 "SOME_TOKEN": "not for the file"}
        with mock.patch.dict(os.environ, given):
            for name in ("AGENTLEDGER_HOME", "XDG_CONFIG_HOME"):
                os.environ.pop(name, None)
            self.install(Launchctl())
        content = plistlib.loads(self.file.read_bytes())
        self.assertEqual(content["EnvironmentVariables"], {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "XDG_DATA_HOME": str(self.root / "share"), "CODEX_HOME": str(Path.cwd() / "relative" / "codex")})
        self.assertEqual(content["StandardOutPath"], str(self.root / "share" / "agentledger" / "serve.log"))

    def test_special_characters_are_escaped(self):
        content = service.plist(["/a & b/<python>"], Path("/x/serve.log"), {})
        self.assertEqual(plistlib.loads(content)["ProgramArguments"], ["/a & b/<python>"])


class InstallTest(ServiceCase):
    def test_loads_the_file_into_the_domain_of_the_user(self):
        run = Launchctl()
        self.install(run)
        domain = "gui/%d" % os.getuid()
        self.assertEqual(run.calls, [["launchctl", "bootout", domain + "/agentledger.dashboard"],
                                     ["launchctl", "bootstrap", domain, str(self.file)]])

    def test_an_older_job_is_unloaded_first(self):
        run = Launchctl(loaded=True)
        self.install(run)
        self.assertEqual(run.actions(), ["bootout", "print", "bootstrap"])

    def test_refuses_on_another_system(self):
        run = Launchctl()
        with mock.patch("agentledger.service.sys.platform", "linux"):
            for action in (lambda: self.install(run), lambda: service.remove(agents_dir=self.agents, run=run),
                           lambda: service.status(agents_dir=self.agents, run=run)):
                with self.assertRaisesRegex(service.ServiceError, "macOS"):
                    action()
        self.assertEqual((run.calls, self.agents.exists()), ([], False))

    def test_refuses_a_port_that_another_program_uses(self):
        run = Launchctl()
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen(1)
            with self.assertRaisesRegex(service.ServiceError, "another program listens on port"):
                self.install(run, other.getsockname()[1])
        self.assertNotIn("bootstrap", run.actions())
        self.assertFalse(self.file.exists())

    def test_refuses_an_impossible_port(self):
        for port in (-1, 65536):
            with self.assertRaisesRegex(service.ServiceError, "port"):
                self.install(Launchctl(), port)

    def test_a_failed_load_gives_the_text_and_leaves_no_file(self):
        with self.assertRaisesRegex(service.ServiceError, "Bootstrap failed: 5"):
            self.install(Launchctl(bootstrap_error="Bootstrap failed: 5: Input/output error\n"))
        self.assertFalse(self.file.exists())


class RemoveAndStatusTest(ServiceCase):
    def test_remove_unloads_and_deletes(self):
        run = Launchctl()
        self.install(run)
        self.assertTrue(service.remove(agents_dir=self.agents, run=run))
        self.assertEqual((run.loaded, self.file.exists()), (False, False))
        self.assertFalse(service.remove(agents_dir=self.agents, run=run))

    def test_status(self):
        def status(run):
            return service.status(agents_dir=self.agents, run=run)

        path = str(self.file)
        self.assertEqual(status(Launchctl()),
                         {"installed": False, "loaded": False, "running": False, "pid": None, "path": path})
        run = Launchctl()
        self.install(run)
        self.assertEqual(status(run), {"installed": True, "loaded": True, "running": True, "pid": 4242, "path": path})
        waiting = Launchctl(loaded=True, printed="x = {\n\tstate = spawn scheduled\n\tstate = running\n}\n")
        self.assertEqual(status(waiting),
                         {"installed": True, "loaded": True, "running": False, "pid": None, "path": path})


if __name__ == "__main__":
    unittest.main()
