"""Keep the dashboard server running after login, as a launchd agent of the user (macOS only, DESIGN 8.3)."""
from __future__ import annotations

import os
import plistlib
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from . import config

LABEL = "agentledger.dashboard"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
UNLOAD_SECONDS = 5.0
# launchd gives the job none of the shell's variables. These say where the store, the config and the transcripts
# are, so the job gets the ones that are set when the service is installed.
FOLDER_VARIABLES = ("AGENTLEDGER_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME")

Runner = Callable[..., Any]  # subprocess.run, or a stand-in


class ServiceError(Exception):
    """The service cannot be installed, removed or read. The text says why."""


def plist(program_args: Sequence[str], log_file: Path, environment: Mapping[str, str]) -> bytes:
    """The content of the launchd agent file."""
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": list(program_args),
        "EnvironmentVariables": dict(environment),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        # A person waits for the page. macOS runs a "Background" job about five times slower.
        "ProcessType": "Interactive",
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
    })


def install(port: int = 8377, *, agents_dir: Optional[Path] = None, run: Runner = subprocess.run) -> Path:
    """Write the agent file and load it. An older service of this name is unloaded first."""
    _check_system()
    if not 1 <= port <= 65535:
        raise ServiceError("the port must be between 1 and 65535")
    if _launchctl(run, "bootout", _target()).returncode == 0:
        _wait_until_unloaded(run)
    if _port_in_use(port):
        raise ServiceError("another program listens on port %d. No service is loaded now: stop that program, or "
                           "install with another --port" % port)
    log_file = config.paths().data_dir.expanduser().absolute() / "serve.log"
    log_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = _agent_file(agents_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write(path, plist([sys.executable, "-m", "agentledger", "serve", "--no-open", "--port", str(port)],
                       log_file, _environment()))
    done = _launchctl(run, "bootstrap", _domain(), str(path))
    if done.returncode != 0:
        path.unlink()  # the file alone would start the service at the next login
        raise ServiceError("launchctl could not load the service: " + _output(done))
    return path


def remove(*, agents_dir: Optional[Path] = None, run: Runner = subprocess.run) -> bool:
    """Unload the service and delete its file. Return False when there was neither."""
    _check_system()
    unloaded = _launchctl(run, "bootout", _target()).returncode == 0
    path = _agent_file(agents_dir)
    installed = path.exists()
    if installed:
        path.unlink()
    return unloaded or installed


def status(*, agents_dir: Optional[Path] = None, run: Runner = subprocess.run) -> Dict[str, Any]:
    """State of the service. Keys: ``installed``, ``loaded``, ``running``, ``pid`` (or None), ``path``."""
    _check_system()
    path = _agent_file(agents_dir)
    done = _launchctl(run, "print", _target())
    loaded = done.returncode == 0
    state = re.search(r"^\s*state = (.+?)\s*$", done.stdout or "", re.MULTILINE) if loaded else None
    pid = re.search(r"^\s*pid = (\d+)\s*$", done.stdout or "", re.MULTILINE) if loaded else None
    return {"installed": path.exists(), "loaded": loaded, "running": bool(state) and state.group(1) == "running",
            "pid": int(pid.group(1)) if pid else None, "path": str(path)}


def _check_system() -> None:
    if sys.platform != "darwin":
        raise ServiceError("the service needs macOS (launchd). On this system, run `agentledger serve` yourself")


def _agent_file(agents_dir: Optional[Path]) -> Path:
    folder = Path(agents_dir) if agents_dir is not None else Path.home() / "Library" / "LaunchAgents"
    return folder / (LABEL + ".plist")


def _environment() -> Dict[str, str]:
    """What the job gets: a fixed PATH, and the same folders that this command reads."""
    environment = {"PATH": PATH}
    for name in FOLDER_VARIABLES:
        if os.environ.get(name):
            # launchd starts the job in another folder, so a relative path would name another place.
            environment[name] = str(Path(os.environ[name]).expanduser().absolute())
    return environment


def _write(path: Path, content: bytes) -> None:
    descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content)


def _domain() -> str:
    return "gui/%d" % os.getuid()


def _target() -> str:
    return "%s/%s" % (_domain(), LABEL)


def _launchctl(run: Runner, *arguments: str) -> Any:
    argv: List[str] = ["launchctl", *arguments]
    return run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _output(done: Any) -> str:
    return ((done.stderr or "").strip() or (done.stdout or "").strip()
            or "exit status %d and no message" % done.returncode)


def _wait_until_unloaded(run: Runner) -> None:
    """``bootout`` can return before the job has ended; until then its port is taken and a new load fails."""
    deadline = time.monotonic() + UNLOAD_SECONDS
    while _launchctl(run, "print", _target()).returncode == 0 and time.monotonic() < deadline:
        time.sleep(0.1)


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1.0)
        return probe.connect_ex(("127.0.0.1", port)) == 0
