"""macOS notifications under agentledger's own name (DESIGN 8.4).

macOS opens the app that sent a notification when somebody clicks it. ``osascript`` sends as Script Editor, so a click
on its notification opens that. A small app, compiled on this Mac, sends as itself and opens the dashboard.
"""
from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import config

BUNDLE_ID = "io.github.derekw00.agentledger"
APP_NAME = "agentledger.app"
_SECONDS = 30.0
_SOURCE_KEY = "AgentledgerSource"
# macOS starts the app without arguments when somebody clicks a notification. {page} is a URL that agentledger makes.
_SOURCE = """use framework "Foundation"
use scripting additions

on run
	set theArgs to (current application's NSProcessInfo's processInfo()'s arguments()) as list
	if (count of theArgs) is 3 then
		display notification (item 3 of theArgs) with title (item 2 of theArgs)
		delay 1
	else
		open location "{page}"
	end if
end run

on reopen
	open location "{page}"
end reopen
"""


def show(title: str, words: str, page: str) -> bool:
    """Show a notification that opens ``page`` on a click. Return False when this system or macOS did not take it.

    The texts are arguments of the app, never a part of its script.
    """
    if sys.platform != "darwin":
        return False
    title, words = ("".join(char for char in part if char.isprintable()) for part in (title, words))
    # -n: a copy that still runs would get no arguments. -g: the window in front stays there.
    _run("/usr/bin/open", "-n", "-g", str(_app(page)), "--args", title, words)
    return True


def _app(page: str) -> Path:
    """The app for ``page``. It is made at the first use, and again when its script or the page changes."""
    source = _SOURCE.replace("{page}", page)
    folder = config.paths().data_dir.expanduser().absolute()
    app = folder / APP_NAME
    if _source_of(app) == source:
        return app
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=str(folder)) as work:
        made = Path(work) / APP_NAME
        _run("/usr/bin/osacompile", "-o", str(made), "-e", source)
        info = made / "Contents" / "Info.plist"
        # The compiler asks for the camera, the contacts and more. This app needs none of them.
        values = {key: value for key, value in plistlib.loads(info.read_bytes()).items()
                  if not key.endswith("UsageDescription")}
        values.update({"CFBundleIdentifier": BUNDLE_ID, "CFBundleName": "agentledger", "LSUIElement": True,
                       _SOURCE_KEY: source})
        info.write_bytes(plistlib.dumps(values))
        _run("/usr/bin/codesign", "--force", "--sign", "-", str(made))
        if app.exists():
            shutil.rmtree(str(app))
        made.rename(app)
    return app


def _source_of(app: Path) -> Any:
    try:
        return plistlib.loads((app / "Contents" / "Info.plist").read_bytes()).get(_SOURCE_KEY)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None


def _run(*command: str) -> None:
    subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=_SECONDS, check=True)
