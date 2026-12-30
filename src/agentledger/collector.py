"""Read Claude Code, Codex CLI and Antigravity transcripts and yield normalized usage records.

This file is self-contained: the hub also sends it to remote machines over ssh and runs it there from stdin.
It uses the standard library only, must stay valid Python 3.8, and never writes a file.
The record contract is in docs/DESIGN.md, sections 3 and 4.
"""
from __future__ import annotations

import argparse
import calendar
import io
import json
import math
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from typing import Any, BinaryIO, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

SCHEMA = 1
VERSION = "0.4.1"
TOOLS = ("claude", "codex", "antigravity")
PREVIEW_CHARS = 200
_MASK_WINDOW = 2000
_DEFINITION_BYTES = 256 * 1024
_MAX_INT = 2 ** 53
_ZSTD_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin", "/usr/bin")

Record = Dict[str, Any]


class Skip(Exception):
    """A file cannot be read; the message is the reason given in its ``file`` record."""


# ---- values -----------------------------------------------------------------------------------------------

def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any) -> Optional[str]:
    """Return a non-empty string that can be encoded as UTF-8, else None."""
    if not isinstance(value, str) or not value:
        return None
    return value if value.isascii() else value.encode("utf-8", "replace").decode("utf-8")


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if abs(value) <= _MAX_INT and math.isfinite(value) else None


def _count(value: Any) -> int:
    number = _num(value)
    return int(number) if number is not None and number > 0 else 0


def _flag(value: Any) -> Optional[int]:
    """Read a boolean that some transcripts write as text."""
    if isinstance(value, str):
        value = {"true": True, "false": False}.get(value.strip().lower())
    return int(value) if isinstance(value, bool) else None


_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(\.\d+)?(?:Z|([+-])(\d\d):?(\d\d))?$")


def _ts(value: Any) -> Optional[float]:
    """Convert ISO-8601 text, epoch seconds or epoch milliseconds to epoch seconds."""
    if isinstance(value, str):
        match = _ISO.match(value)
        if not match:
            return None
        year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
        if not (1970 <= year and 1 <= month <= 12 and 1 <= day <= 31):
            return None
        seconds = calendar.timegm((year, month, day, hour, minute, second)) + float(match.group(7) or 0)
        if match.group(8):
            offset = int(match.group(9)) * 3600 + int(match.group(10)) * 60
            seconds += -offset if match.group(8) == "+" else offset
        return float(seconds)
    number = _num(value)
    if number is None or number <= 0:
        return None
    return number / 1000.0 if number > 1e11 else float(number)


# ---- text and secrets -------------------------------------------------------------------------------------

# A backslash stands before each quote in JSON text that is itself inside a JSON string, or more than one.
_OPEN = r"\\{0,7}"
_VALUE = r"[A-Za-z0-9._~+/=-]"
# Not \b: that takes "_" and the letters of every script for a part of the word.
_START = r"(?<![A-Za-z0-9])"
# The same, or directly after a line end that is written as \n in a JSON or shell string.
_WORD = r"(?:" + _START + r"|(?<=\\[nrt]))"
# What follows a label: a quoted text, or everything up to a space or a separator. The look-ahead keeps the host of a
# URL whose user name ends with a label.
_LABELED = (r"(?!\[masked\]@)(?:(?:Bearer|Basic)\s+)?(?:" + _OPEN + r"\"[^\"]*(?:\"|$)|" + _OPEN + r"'[^']*(?:'|$)"
            r"|[^\s\"',;&]+)")


def _until(group: int) -> str:
    """A pattern for the rest of a quoted text on one line. The group holds the opening quote and its backslashes."""
    return r"(?:(?!\%d)(?:\\+.|.))+" % group


# Each pattern must run in linear time: no nested repeats, and a bound on one of two neighbors that can match the
# same characters.
_MASKS = (
    (re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
                r".*?(?:-----END [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----|$)", re.S), "[masked]"),
    # scheme://user:PASSWORD@host
    (re.compile(r"(://[^\s/?#:@\"'<>]*:)[^\s/?#\"'<>]+(?=@)"), r"\1[masked]"),
    (re.compile(_START + r"sk-[A-Za-z0-9_-]{8,}"), "[masked]"),
    (re.compile(_START + r"(?:gh[a-z]_|github_pat_)[A-Za-z0-9_]{8,}"), "[masked]"),
    (re.compile(_START + r"xox[a-z]-[A-Za-z0-9-]{8,}"), "[masked]"),
    (re.compile(_START + r"(?:AKIA|ASIA)[A-Z0-9]{12,}"), "[masked]"),
    (re.compile(_START + r"AIza[A-Za-z0-9_-]{20,}"), "[masked]"),
    (re.compile(_START + r"eyJ[A-Za-z0-9_-]{5,1000}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?"), "[masked]"),
    (re.compile(_START + r"(?:[rs]k_(?:live|test)_|glpat-|ya29\.)" + _VALUE + r"{8,}"), "[masked]"),
    # Names such as npm_lifecycle_event are ordinary text; a token has a digit or a capital letter.
    (re.compile(_START + r"(?:hf|npm)_(?=[a-z]{0,40}[A-Z0-9])[A-Za-z0-9]{8,}"), "[masked]"),
    (re.compile(_START + r"(Bearer\s+)" + _VALUE + r"{8,}", re.I), r"\1[masked]"),
    (re.compile(_START + r"(Authorization" + _OPEN + r"[\"']?\s*[=:]\s*" + _OPEN + r"[\"']?Basic\s+)"
                + _VALUE + r"{8,}", re.I), r"\1[masked]"),
    # --password VALUE, and also --db-password VALUE or --github_token VALUE: up to four words before the name.
    (re.compile(r"(?<![A-Za-z0-9-])(--(?:[A-Za-z0-9]{1,20}[_-]){0,4}(?:password|passwd|secret|token|api[_-]?key)\s+)"
                r"(?!--)"
                r"(?:" + _OPEN + r"\"" + _VALUE + r"{8}[^\"]*(?:\"|$)|" + _OPEN + r"'" + _VALUE + r"{8}[^']*(?:'|$)"
                r"|" + _VALUE + r"{8}[^\s\"',;&]*)", re.I), r"\1[masked]"),
    # -u USER:PASSWORD. A value that starts with // is the rest of a URL.
    (re.compile(r"(?<![A-Za-z0-9-])((?:-u|--user)\s+(" + _OPEN + r"[\"'])?[^\s:\"']*:)(?!//)"
                r"(?(2)" + _until(2) + r"|(?:(?!" + _OPEN + r"[\"'])[^\s;&])+)"), r"\1[masked]"),
    # A cookie header, up to the quote that opened the header or its value, else to the end of the line or the next
    # quote that is not around a cookie value. A cookie has a name and "=", so "the cookie: it expires" is kept.
    (re.compile(r"((?:(" + _OPEN + r"[\"'])|" + _WORD + r")(?:Set-)?Cookie(?:" + _OPEN + r"[\"'])?\s*:\s*"
                r"(" + _OPEN + r"[\"'])?)(?=[^\s=;,\"']{1,200}=)"
                r"(?(3)" + _until(3) + r"|(?(2)" + _until(2) + r"|(?:=" + _OPEN + r"\"[^\"\n]*\""
                r"|=" + _OPEN + r"'[^'\n]*'|(?!" + _OPEN + r"[\"']).)+))", re.I), r"\1[masked]"),
    (re.compile(r"((?:password|passwd|secret|token|api[_-]?key)[\w.-]{0,40}" + _OPEN + r"[\"']?\s*[=:]\s*)"
                + _LABELED, re.I), r"\1[masked]"),
    # "First pass: read it" and "credentials: 'include'" are ordinary text, so these words need more than a colon.
    (re.compile(r"((?:(?:passphrase|(?:account|private|access)[_-]?key|(?<=[_.])(?:pass|pwd))" + _OPEN + r"[\"']?\s*"
                r"(?:=(?!=)|:(?!:))"
                r"|(?:credentials|" + _WORD + r"(?:pass|pwd))" + _OPEN + r"[\"']?\s*=(?!=)"
                r"|" + _WORD + r"(?:pass|pwd)" + _OPEN + r"[\"']?\s*:(?=\s*" + _OPEN + r"[\"']))\s*)"
                + _LABELED, re.I), r"\1[masked]"),
)


def mask(text: str) -> str:
    """Replace common secret shapes with ``[masked]``."""
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text


def _short(value: Any, limit: int = PREVIEW_CHARS) -> Optional[str]:
    """Collapse whitespace, mask secrets, then cut."""
    text = _str(value)
    if not text:
        return None
    text = " ".join(text.split())
    if len(text) > _MASK_WINDOW:
        # The last word may be the first half of a secret, and a mask before it can move it into the preview.
        text = text[:_MASK_WINDOW]
        text = text.rpartition(" ")[0] or text
    # Masking runs before the cut: a secret cut in half would no longer have a known shape.
    return mask(text)[:limit].strip() or None


_REMINDERS = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*)+", re.S)
_COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_BASH_INPUT = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)


def _typed(text: str) -> Tuple[str, Optional[str]]:
    """Return (typed text, slash command) of a prompt line that has no leading reminder blocks."""
    if text.startswith(("<command-name>", "<command-message>")):
        name = _COMMAND_NAME.search(text)
        args = _COMMAND_ARGS.search(text)
        if name and name.group(1):
            command = _short("/" + name.group(1).lstrip("/"), 100)
            return (args.group(1) if args else ""), command
    if text.startswith("<bash-input>"):
        shell = _BASH_INPUT.match(text)
        if shell:
            return shell.group(1), None
    return text, None


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    parts = [_dict(block) for block in _list(content)]
    return "\n".join(p["text"] for p in parts if p.get("type") == "text" and isinstance(p.get("text"), str))


# ---- reading files ----------------------------------------------------------------------------------------

def _check_regular(mode: int) -> None:
    if not stat.S_ISREG(mode):
        raise Skip("not a regular file")


def _open_checked(path: str, flags: int) -> int:
    """The path can change after the first check, so do not wait for a FIFO or follow a link, and check again."""
    descriptor = os.open(path, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        _check_regular(os.fstat(descriptor).st_mode)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _open_regular(path: str) -> BinaryIO:
    """Open a file for reading. A link, a FIFO, a device or a folder raises ``Skip`` and is not opened."""
    _check_regular(os.lstat(path).st_mode)
    return open(path, "rb", opener=_open_checked)


class _Lines:
    """Counts the lines of one transcript and decodes those that can matter."""

    def __init__(self) -> None:
        self.lines = 0
        self.bad = 0

    def read(self, handle: Iterable[bytes], wanted: Optional[Any]) -> Iterator[Record]:
        """Yield the decoded lines. ``wanted`` is a regular expression tested on the raw line first."""
        self.lines = self.bad = 0
        for raw in handle:
            body = raw.strip()
            if not body:
                continue
            self.lines += 1
            whole = body.startswith(b"{") and body.endswith(b"}")
            if whole and wanted is not None and not wanted.search(body):
                continue
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                data = None
            if isinstance(data, dict):
                yield data
            elif raw.endswith(b"\n"):
                self.bad += 1
            # A last line with no newline is still being written: it is not a bad line.


def _zstd_program() -> Optional[str]:
    return shutil.which("zstd") or shutil.which("zstd", path=os.pathsep.join(_ZSTD_DIRS))


def _zstd_lines(path: str) -> Iterator[bytes]:
    """Stream the lines of a zstd file with the first decompressor that this machine has."""
    try:
        from compression import zstd  # type: ignore  # Python 3.14+
    except ImportError:
        zstd = None
    if zstd is not None:
        with _open_regular(path) as source, zstd.open(source, "rb") as handle:
            yield from handle
        return
    try:
        import zstandard  # type: ignore
    except ImportError:
        zstandard = None
    if zstandard is not None:
        with _open_regular(path) as source:
            with zstandard.ZstdDecompressor().stream_reader(source, read_across_frames=True) as reader:
                yield from io.BufferedReader(reader)
        return
    with _open_regular(path) as source:
        program = _zstd_program()
        if program is None:
            raise Skip("no zstd")
        process = subprocess.Popen([program, "-dcq"], stdin=source, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
    try:
        assert process.stdout is not None
        yield from process.stdout
        if process.wait() != 0:
            raise Skip("zstd failed")
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.kill()
        process.wait()


def _file_lines(path: str) -> Iterator[bytes]:
    if path.endswith(".zst"):
        yield from _zstd_lines(path)
        return
    with _open_regular(path) as handle:
        yield from handle


def _parse(path: str, lines: _Lines, new_parser: Callable[[], Any]) -> List[Record]:
    """Run a transcript through a parser; read again without the raw-line test when that found nothing."""
    parser = new_parser()
    for data in lines.read(_file_lines(path), parser.WANTED):
        parser.feed(data)
    if lines.lines and not parser.used:
        parser = new_parser()
        for data in lines.read(_file_lines(path), None):
            parser.feed(data)
    return parser.finish() if parser.used else []


def _event(tool: str, ident: str, thread: Optional[str], prompt: Optional[str], ts: Optional[float], kind: str,
           n: Optional[float] = None, s: Optional[str] = None) -> Record:
    return {"k": "event", "tool": tool, "id": ident, "thread": thread, "prompt": prompt, "ts": ts,
            "type": kind, "n": n, "s": s}


def _thread(tool: str, ident: str, kind: str, **known: Any) -> Record:
    record: Record = {"k": "thread", "tool": tool, "id": ident, "kind": kind}
    for key in ("parent", "spawn", "run", "agent_type", "label", "phase", "cwd", "branch", "entry", "version",
                "title", "first_ts", "last_ts", "reported_cost"):
        record[key] = known.get(key)
    record["stub"] = known.get("stub", 0)
    return record


def _wanted(types: Iterable[str]) -> Any:
    return re.compile(b'"type":"(?:' + "|".join(types).encode("ascii") + b')"')


# ---- Claude Code ------------------------------------------------------------------------------------------

class ClaudeFile(NamedTuple):
    """What the path of a Claude Code transcript says about it."""

    path: str
    kind: str
    ident: str
    parent: Optional[str]
    run: Optional[str]
    mirror: Optional[str]


_AGENT_FILE = re.compile(r"(workflow-)?agent-(.+)\.jsonl$")
_ORIGINS = {"human": "human", "task-notification": "notification", "peer": "peer", "auto-continuation": "auto"}
_MACHINE_TEXT = (
    ("<task-notification>", "notification"), ("<scheduled-task>", "notification"), ("<relay>", "notification"),
    ("<side-sessions-event>", "notification"), ("<ci-monitor-event>", "notification"), ("<wake>", "auto"),
)
_CAVEAT = "<local-command-caveat>"
_LOCAL_OUTPUT = ("<local-command-", "<bash-stdout>", "<bash-stderr>")
_INTERRUPT = "[Request interrupted by user"
_NOTIFICATION = "<task-notification>"
_NOTIFICATION_FIELD = re.compile(r"<(task-id|tool-use-id|status)>\s*([^<>]{1,200}?)\s*</\1>")
_NOT_ENDED = ("async_launched", "running", "pending")
_ATTACHMENT_FLAGS = {"workflow_keyword_request": "workflow_keyword", "ultra_effort_enter": "ultra_effort"}


def classify_claude(root: str, path: str) -> Optional[ClaudeFile]:
    """Return what a ``.jsonl`` path under the projects folder is, or None when it is not a transcript."""
    parts = os.path.relpath(path, root).split(os.sep)
    name = parts[-1]
    if name == "journal.jsonl":
        return None
    mirror = parts[0] if parts[0].startswith("ssh-") else None
    agent = _AGENT_FILE.match(name)
    if len(parts) == 2:
        if agent:
            return ClaudeFile(path, "workflow_agent" if agent.group(1) else "agent", agent.group(2), None, None, mirror)
        return ClaudeFile(path, "main", name[:-len(".jsonl")], None, None, mirror)
    if not agent or parts[2:3] != ["subagents"]:
        return None
    if len(parts) == 4:
        return ClaudeFile(path, "agent", agent.group(2), parts[1], None, mirror)
    if len(parts) == 6 and parts[3] == "workflows":
        return ClaudeFile(path, "workflow_agent", agent.group(2), parts[1], parts[4], mirror)
    return None


class _Facts:
    """What the lines say about their session: the first program and version, the most frequent folder and branch."""

    def __init__(self) -> None:
        self.first: Dict[str, str] = {}
        self.seen: Dict[str, Dict[str, List[int]]] = {"cwd": {}, "branch": {}}
        self.lines = 0

    def add(self, line: Record) -> None:
        self.lines += 1
        if len(self.first) < 2:
            for key, field in (("entry", "entrypoint"), ("version", "version")):
                value = _str(line.get(field))
                if value:
                    self.first.setdefault(key, value)
        for key, field in (("cwd", "cwd"), ("branch", "gitBranch")):
            value = _str(line.get(field))
            if value:
                tally = self.seen[key].setdefault(value, [0, 0])
                tally[0] += 1
                tally[1] = self.lines

    def result(self) -> Dict[str, str]:
        found = dict(self.first)
        for key, tallies in self.seen.items():
            if tallies:
                found[key] = max(tallies, key=lambda value: tallies[value])
        return found


class _ClaudeParser:
    """Turns the lines of one Claude Code transcript into records."""

    TYPES = ("assistant", "user", "system", "attachment", "custom-title", "ai-title", "pr-link", "cost-state")
    WANTED = _wanted(TYPES)

    def __init__(self, source: ClaudeFile, meta: Dict[str, Any], store_text: bool) -> None:
        self.source = source
        self.meta = meta
        self.store_text = store_text
        self.used = 0
        self.prompt: Optional[str] = None
        self.first_ts: Optional[float] = None
        self.last_ts: Optional[float] = None
        self.session: Optional[str] = None
        self.saw_origin = False
        self.caveats: Set[str] = set()
        self.calls: Dict[str, Record] = {}
        self.totals: Dict[str, int] = {}
        self.blocks: Set[str] = set()
        self.tool_names: Dict[str, Optional[str]] = {}
        self.prompts: Dict[str, Record] = {}
        self.ranks: Dict[str, int] = {}
        self.spawns: Dict[str, Record] = {}
        self.events: Dict[str, Record] = {}
        self.threads: Dict[str, Record] = {}
        self.titles: Dict[str, str] = {}
        self.cost: Optional[float] = None
        self.tasks: Dict[str, str] = {}
        self.own_facts = _Facts()
        self.any_facts = _Facts()
        self.handlers: Dict[str, Callable[[Record, Optional[float]], None]] = {
            "assistant": self._assistant, "user": self._user, "system": self._system,
            "attachment": self._attachment, "custom-title": self._title, "ai-title": self._title,
            "pr-link": self._pr_link, "cost-state": self._cost_state,
        }

    def feed(self, line: Record) -> None:
        kind = line.get("type")
        handler = self.handlers.get(kind) if isinstance(kind, str) else None
        if handler is None:
            return
        self.used += 1
        ts = _ts(line.get("timestamp"))
        if ts is not None:
            if self.first_ts is None:
                self.first_ts = ts
            self.last_ts = ts
        self._facts(line)
        handler(line, ts)

    def _facts(self, line: Record) -> None:
        session = _str(line.get("sessionId"))
        if self.session is None:
            self.session = session
        own = self.source.kind != "main" or session == self.source.ident
        (self.own_facts if own else self.any_facts).add(line)

    def _thread_of(self, line: Record) -> str:
        """The thread a line belongs to. It can differ from the file: sessions can start from copied lines."""
        agent, session = _str(line.get("agentId")), _str(line.get("sessionId"))
        thread = agent or session or self.source.ident
        if thread != self.source.ident and thread not in self.threads:
            self.threads[thread] = _thread("claude", thread, "agent" if agent else "main",
                                           parent=session if agent else None, stub=1)
        return thread

    def _is_own(self, line: Record) -> bool:
        return _str(line.get("sessionId")) in (None, self.source.ident)

    def _add_events(self, line: Record, ts: Optional[float],
                    found: Sequence[Tuple[str, str, Optional[float], Optional[str]]]) -> None:
        """Add (type, suffix, n, s) events; the suffix is part of the id only when a line gives several."""
        if not found:
            return
        thread = self._thread_of(line)
        base = _str(line.get("uuid"))
        for kind, suffix, n, s in found:
            if base is None:
                ident = "%s:%s:%s" % (thread, ts, suffix)
            else:
                ident = base if len(found) == 1 else base + ":" + suffix
            self.events.setdefault(ident, _event("claude", ident, thread, self.prompt, ts, kind, n, s))

    # assistant lines

    def _assistant(self, line: Record, ts: Optional[float]) -> None:
        message = _dict(line.get("message"))
        if line.get("isApiErrorMessage"):
            reason = _short(line.get("error"), 80) or _short(line.get("apiError"), 80)
            self._add_events(line, ts, [("api_error", "api_error", None, reason)])
            return
        ident = _str(message.get("id")) or _str(line.get("uuid"))
        model = _str(message.get("model"))
        if model == "<synthetic>" or ident is None:
            return
        call = self.calls.get(ident)
        if call is None:
            call = self.calls[ident] = {
                "k": "call", "tool": "claude", "id": ident, "thread": self._thread_of(line), "prompt": self.prompt,
                "ts": ts, "model": None, "req_model": None, "effort": None, "in": 0, "cr": 0, "cw": 0, "cw1h": 0,
                "out": 0, "think": 0, "speed": None, "stop": None, "tools": 0, "skill": None,
            }
        attribution = _dict(line.get("attribution"))
        for key, value in (("model", model), ("req_model", _str(line.get("requestedModel"))),
                           ("effort", _str(line.get("effort"))),
                           ("skill", _str(line.get("attributionSkill")) or _str(attribution.get("Skill")))):
            if call[key] is None:
                call[key] = value
        self._usage(call, message)
        for block in _list(message.get("content")):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                self._tool_use(block, call, ts)

    def _usage(self, call: Record, message: Record) -> None:
        """Keep the line with the largest token total: a streamed line can hold a partial count."""
        usage = _dict(message.get("usage"))
        lifetimes = _dict(usage.get("cache_creation"))
        written = _count(usage.get("cache_creation_input_tokens"))
        # Some copied lines have every count set to zero except the lifetime split: the total decides.
        long_write = min(written, _count(lifetimes.get("ephemeral_1h_input_tokens")))
        tokens = {
            "in": _count(usage.get("input_tokens")), "cr": _count(usage.get("cache_read_input_tokens")),
            "cw": max(0, written - long_write), "cw1h": long_write, "out": _count(usage.get("output_tokens")),
            "think": _count(_dict(usage.get("output_tokens_details")).get("thinking_tokens")),
        }
        total = sum(tokens.values()) - tokens["think"]
        speed, stop = _str(usage.get("speed")), _str(message.get("stop_reason"))
        if total >= self.totals.get(call["id"], -1):
            self.totals[call["id"]] = total
            call.update(tokens)
            call["speed"] = speed or call["speed"]
            call["stop"] = stop or call["stop"]
        else:
            call["speed"] = call["speed"] or speed
            call["stop"] = call["stop"] or stop

    def _tool_use(self, block: Record, call: Record, ts: Optional[float]) -> None:
        ident, name = _str(block.get("id")), _str(block.get("name"))
        if ident is None:
            call["tools"] += 1
            return
        if ident in self.blocks:
            return
        self.blocks.add(ident)
        call["tools"] += 1
        self.tool_names[ident] = name
        given = _dict(block.get("input"))
        if name in ("Agent", "Task"):
            self._spawn(ident, call, ts, "agent", _short(given.get("description")), given)
        elif name == "Workflow":
            self._spawn(ident, call, ts, "workflow", _short(given.get("name")) or _short(given.get("workflow")), given)
        elif name == "Skill":
            self.events.setdefault(ident, _event("claude", ident, call["thread"], self.prompt, ts, "skill", None,
                                                 _short(given.get("skill"))))

    def _spawn(self, ident: str, call: Record, ts: Optional[float], kind: str, label: Optional[str],
               given: Record) -> None:
        self.spawns[ident] = {
            "k": "spawn", "tool": "claude", "id": ident, "thread": call["thread"], "call": call["id"],
            "prompt": self.prompt, "ts": ts, "kind": kind, "agent_type": _str(given.get("subagent_type")),
            "req_model": _str(given.get("model")), "req_effort": _str(given.get("effort")),
            "background": _flag(given.get("run_in_background")), "label": label, "run": None, "child": None,
            "status": None,
        }

    # user lines

    def _user(self, line: Record, ts: Optional[float]) -> None:
        content = _dict(line.get("message")).get("content")
        results = [b for b in _list(content) if isinstance(b, dict) and b.get("type") == "tool_result"]
        if results:
            self._tool_results(line, ts, results)
            return
        text = _content_text(content)
        self._notification(text)
        if line.get("interruptedByCancel") is True or text.startswith(_INTERRUPT):
            self._add_events(line, ts, [("interrupt", "interrupt", None, None)])
        elif not line.get("isCompactSummary"):
            self._prompt_line(line, ts, text)

    def _tool_results(self, line: Record, ts: Optional[float], results: List[Record]) -> None:
        found: List[Tuple[str, str, Optional[float], Optional[str]]] = []
        for number, block in enumerate(results):
            ident = _str(block.get("tool_use_id"))
            failed = block.get("is_error") is True
            if failed:
                found.append(("tool_error", ident or str(number), None, self.tool_names.get(ident or "")))
            spawn = self.spawns.get(ident or "")
            if spawn is not None:
                result = _dict(line.get("toolUseResult"))
                self._spawn_result(spawn, result, failed)
                for task in (_str(result.get("agentId")), _str(result.get("taskId"))):
                    if task:
                        self.tasks[task] = spawn["id"]
        denial = _short(line.get("toolDenialKind"), 80)
        if denial:
            found.append(("denial", "denial", None, denial))
        self._add_events(line, ts, found)

    @staticmethod
    def _spawn_result(spawn: Record, result: Record, failed: bool) -> None:
        spawn["status"] = _str(result.get("status")) or ("error" if failed else None)
        spawn["child"] = _str(result.get("agentId"))
        spawn["run"] = _str(result.get("runId"))
        spawn["label"] = spawn["label"] or _short(result.get("workflowName"))
        if spawn["background"] is None and not failed and spawn["status"]:
            spawn["background"] = int(spawn["status"] == "async_launched")

    def _notification(self, text: str) -> None:
        """Read how a background agent or workflow ended from the message that the tool writes about it."""
        if _NOTIFICATION not in text:
            return
        text = _REMINDERS.sub("", text, count=1).lstrip()
        if text.startswith(_NOTIFICATION):
            # The summary and the result hold the agent's own words, which can contain the same tags.
            found = dict(_NOTIFICATION_FIELD.findall(text.split("<summary>", 1)[0].split("<result>", 1)[0]))
            self._ended(found.get("tool-use-id"), found.get("task-id"), found.get("status"))

    def _ended(self, tool_use: Optional[str], task: Optional[str], status: Optional[str]) -> None:
        # An agent that got a follow-up message ends again, under the tool use id of that message.
        spawn = self.spawns.get(tool_use or "") or self.spawns.get(self.tasks.get(task or "", ""))
        if spawn is not None and status and status not in _NOT_ENDED:
            spawn["status"] = status

    def _prompt_line(self, line: Record, ts: Optional[float], text: str) -> None:
        ident = _str(line.get("promptId")) or _str(line.get("uuid"))
        if ident is None:
            return
        self.prompt = ident
        if self.source.kind != "main":
            return
        text = _REMINDERS.sub("", text, count=1) if text.lstrip().startswith("<system-reminder>") else text.lstrip()
        if text.startswith(_CAVEAT):
            self.caveats.add(ident)
        origin = self._origin(line, text, ident)
        if line.get("origin"):
            self.saw_origin = True
        rank = 3 if origin == "human" else 2 if origin != "unknown" else 0 if line.get("isMeta") else 1
        record = self.prompts.get(ident)
        if record is None:
            record = self.prompts[ident] = {
                "k": "prompt", "tool": "claude", "id": ident, "thread": None, "ts": None, "origin": None,
                "root": None, "text": None, "chars": 0, "command": None, "flags": [],
            }
        root = _str(line.get("turnPromptId"))
        if record["root"] is None and root != ident:
            record["root"] = root
        if rank > self.ranks.get(ident, -1):
            self.ranks[ident] = rank
            typed, command = _typed(text)
            record.update(thread=self._thread_of(line), ts=ts, origin=origin, command=command,
                          chars=len(" ".join(typed.split())),
                          text=_short(typed) if self.store_text and origin == "human" else None)

    def _origin(self, line: Record, text: str, ident: str) -> str:
        given = line.get("origin")
        kind = _str(given.get("kind") if isinstance(given, dict) else given)
        origin = _ORIGINS.get(kind, "unknown") if kind else None
        if origin in (None, "human", "unknown"):
            for start, meaning in _MACHINE_TEXT:
                if text.startswith(start):
                    return meaning
        if origin is not None:
            return origin
        # Looking only at earlier lines keeps the answer the same while the file grows.
        if line.get("isMeta") or self.saw_origin or text.startswith(_LOCAL_OUTPUT):
            return "unknown"
        if ident in self.caveats and text.startswith("<command-name>"):
            return "unknown"
        return "human"

    # other lines

    def _system(self, line: Record, ts: Optional[float]) -> None:
        subtype = line.get("subtype")
        if subtype == "compact_boundary":
            meta = _dict(line.get("compactMetadata"))
            found = ("compaction", "compaction", _num(meta.get("preTokens")), _short(meta.get("trigger"), 80))
        elif subtype == "api_error":
            error = line.get("error")
            reason = _dict(error).get("message") if isinstance(error, dict) else error
            found = ("api_error", "api_error", None, _short(reason, 80))
        elif subtype == "turn_duration":
            found = ("turn_end", "turn_end", _num(line.get("durationMs")), None)
        else:
            return
        self._add_events(line, ts, [found])

    def _attachment(self, line: Record, ts: Optional[float]) -> None:
        given = _dict(line.get("attachment"))
        kind = given.get("type")
        if kind == "queued_command":
            self._notification(_content_text(given.get("prompt")))
        elif kind == "task_status":
            self._ended(None, _str(given.get("taskId")), _str(given.get("status")))
        flag = _ATTACHMENT_FLAGS.get(kind) if isinstance(kind, str) else None
        record = self.prompts.get(self.prompt or "")
        if flag and record is not None and flag not in record["flags"]:
            record["flags"] = sorted(record["flags"] + [flag])

    def _title(self, line: Record, ts: Optional[float]) -> None:
        title = _short(line.get("customTitle") if line["type"] == "custom-title" else line.get("aiTitle"))
        if title and self._is_own(line):
            self.titles[line["type"]] = title

    def _pr_link(self, line: Record, ts: Optional[float]) -> None:
        thread = self._thread_of(line)
        number, url = _num(line.get("prNumber")), _short(line.get("prUrl"))
        if number is None and url is None:
            return
        ident = "%s:pr:%s#%s" % (thread, _str(line.get("prRepository")) or "", url if number is None else number)
        self.events.setdefault(ident, _event("claude", ident, thread, self.prompt, ts, "pr_link", number, url))

    def _cost_state(self, line: Record, ts: Optional[float]) -> None:
        cost = _num(line.get("totalCostUSD"))
        if cost is not None and self._is_own(line):
            self.cost = float(cost)

    def finish(self) -> List[Record]:
        source, facts = self.source, dict(self.any_facts.result(), **self.own_facts.result())
        for spawn in self.spawns.values():
            # Lines copied from an earlier session can stop before the agent ended. Its own file knows more.
            if spawn["status"] == "async_launched" and source.kind == "main" and spawn["thread"] != source.ident:
                spawn["status"] = None
        own = _thread(
            "claude", source.ident, source.kind,
            parent=None if source.kind == "main" else source.parent or self.session,
            spawn=_str(self.meta.get("toolUseId")), run=source.run, agent_type=_str(self.meta.get("agentType")),
            label=_short(self.meta.get("description")), phase=_short(self.meta.get("workflowPhase")),
            title=self.titles.get("custom-title") or self.titles.get("ai-title"),
            first_ts=self.first_ts, last_ts=self.last_ts, reported_cost=self.cost, **facts)
        records = [own]
        for group in (self.threads, self.prompts, self.calls, self.spawns, self.events):
            records.extend(group.values())
        return _stamp(records, source.mirror, self.first_ts)


def _stamp(records: List[Record], mirror: Optional[str], src_ts: Optional[float]) -> List[Record]:
    for record in records:
        record["mirror"] = mirror
        record["src_ts"] = src_ts
    return records


def _read_json(path: str) -> Dict[str, Any]:
    """Read a small JSON object. A missing or bad file, or one that is not a regular file, gives an empty dict."""
    try:
        with _open_regular(path) as handle:
            return _dict(json.loads(handle.read()))
    except (Skip, OSError, ValueError, RecursionError):
        return {}


def _run_records(path: str, session: str, mirror: Optional[str], lines: _Lines) -> List[Record]:
    """Read a workflow run summary."""
    with _open_regular(path) as handle:
        raw = handle.read()
    lines.lines = 1
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        lines.bad = 1
        return []
    start = _ts(data.get("startTime"))
    record = {
        "k": "run", "tool": "claude", "id": _str(data.get("runId")) or os.path.basename(path)[:-len(".json")],
        "thread": session, "name": _short(data.get("workflowName")), "status": _str(data.get("status")),
        "agents": _count(data.get("agentCount")), "duration_ms": _num(data.get("durationMs")), "start_ts": start,
    }
    return _stamp([record], mirror, start)


# ---- Codex CLI --------------------------------------------------------------------------------------------

_REFUSED = ("declined", "denied", "rejected")


class _CodexParser:
    """Turns the lines of one Codex rollout into records."""

    WANTED = _wanted((
        "session_meta", "turn_context", "token_usage_record", "compacted", "token_count", "user_message",
        "task_started", "task_complete", "turn_aborted", "item_completed", "thread_settings_applied",
        "function_call", "configuration_update",
    ))

    def __init__(self, path: str, store_text: bool) -> None:
        self.path = path
        self.store_text = store_text
        self.used = 0
        self.meta: Optional[Record] = None
        self.ident = _rollout_id(path)
        self.history_end = 0
        self.model: Optional[str] = None
        self.effort: Optional[str] = None
        self.turn: Optional[str] = None
        self.first_ts: Optional[float] = None
        self.last_ts: Optional[float] = None
        self.last_total: Any = None
        self.calls: Dict[str, Record] = {}
        self.old_calls: Dict[str, Record] = {}
        self.prompts: Dict[str, Record] = {}
        self.texts: Dict[str, str] = {}
        self.spawns: Dict[str, Record] = {}
        self.children: Dict[str, str] = {}
        self.events: Dict[str, Record] = {}
        self.limits: Dict[str, List[Record]] = {}
        self.top = {
            "session_meta": self._session_meta, "turn_context": self._turn_context,
            "token_usage_record": self._usage_record, "compacted": self._compacted,
        }
        self.nested = {
            ("event_msg", "token_count"): self._token_count, ("event_msg", "user_message"): self._user_message,
            ("event_msg", "task_started"): self._task_started, ("event_msg", "task_complete"): self._task_complete,
            ("event_msg", "turn_aborted"): self._turn_aborted, ("event_msg", "item_completed"): self._item,
            ("event_msg", "thread_settings_applied"): self._settings,
            ("response_item", "function_call"): self._function_call,
            ("response_item", "configuration_update"): self._configuration,
        }

    def feed(self, line: Record) -> None:
        payload = _dict(line.get("payload"))
        kind, inner = _str(line.get("type")), _str(payload.get("type"))
        handler = self.top.get(kind or "") or self.nested.get((kind or "", inner or ""))
        if handler is None:
            return
        self.used += 1
        ts = _ts(line.get("timestamp"))
        if ts is not None and self.first_ts is None:
            self.first_ts = ts
        ordinal = line.get("ordinal")
        # A forked agent file starts with the parent's history, which belongs to the parent's records.
        if kind != "session_meta" and isinstance(ordinal, int) and ordinal < self.history_end:
            return
        if ts is not None:
            self.last_ts = ts
        handler(payload, ts)

    def _thread_of(self, payload: Record) -> str:
        return _str(payload.get("thread_id")) or self.ident

    def _event(self, ident: str, payload: Record, prompt: Optional[str], ts: Optional[float], kind: str,
               n: Optional[float] = None, s: Optional[str] = None) -> None:
        self.events.setdefault(ident, _event("codex", ident, self._thread_of(payload), prompt, ts, kind, n, s))

    def _session_meta(self, payload: Record, ts: Optional[float]) -> None:
        if self.meta is None:
            self.meta = payload
            self.ident = _str(payload.get("id")) or self.ident
            self.history_end = _count(payload.get("subagent_history_start_ordinal"))

    def _turn_context(self, payload: Record, ts: Optional[float]) -> None:
        self.model = _str(payload.get("model")) or self.model
        if "effort" in payload:
            self.effort = _str(payload["effort"])
        self.turn = self.turn or _str(payload.get("turn_id"))

    def _settings(self, payload: Record, ts: Optional[float]) -> None:
        settings = _dict(payload.get("thread_settings"))
        self.model = _str(settings.get("model")) or self.model
        if "reasoning_effort" in settings:
            self.effort = _str(settings["reasoning_effort"])

    def _configuration(self, payload: Record, ts: Optional[float]) -> None:
        self.model = _str(payload.get("model")) or self.model
        self.effort = _str(_dict(payload.get("reasoning")).get("effort")) or self.effort

    def _call(self, ident: str, payload: Record, usage: Record, ts: Optional[float]) -> Record:
        cached, written = _count(usage.get("cached_input_tokens")), _count(usage.get("cache_write_input_tokens"))
        return {
            "k": "call", "tool": "codex", "id": ident, "thread": self._thread_of(payload),
            "prompt": _str(payload.get("turn_id")) or self.turn, "ts": ts,
            "model": _str(payload.get("model")) or self.model, "req_model": None, "effort": self.effort,
            "in": max(0, _count(usage.get("input_tokens")) - cached - written), "cr": cached, "cw": written,
            "cw1h": 0, "out": _count(usage.get("output_tokens")),
            "think": _count(usage.get("reasoning_output_tokens")), "speed": None, "stop": None, "tools": 0,
            "skill": None,
        }

    def _usage_record(self, payload: Record, ts: Optional[float]) -> None:
        ident = _str(payload.get("response_id")) or "%s:%s" % (self._thread_of(payload), ts)
        self.calls.setdefault(ident, self._call(ident, payload, _dict(payload.get("usage")), ts))

    def _token_count(self, payload: Record, ts: Optional[float]) -> None:
        """Usage in the form that older versions wrote; used only when the file has no usage records."""
        self._plan_limits(_dict(payload.get("rate_limits")), ts)
        info = _dict(payload.get("info"))
        usage, total = _dict(info.get("last_token_usage")), info.get("total_token_usage")
        if not usage or (total is not None and total == self.last_total):
            return
        self.last_total = total
        ident = "%s:%s" % (self.ident, ts)
        if ident in self.old_calls:
            ident += ":%d" % _count(_dict(total).get("total_tokens"))
        self.old_calls.setdefault(ident, self._call(ident, payload, usage, ts))

    def _plan_limits(self, given: Record, ts: Optional[float]) -> None:
        """Keep a reading when it differs from the one before it, and the last one, which says how new it is."""
        if ts is None:
            return
        scope = _short(given.get("limit_name"), 100)
        ident = _str(given.get("limit_id"))
        if scope is None and ident not in (None, "codex"):
            scope = _short(ident, 100)
        for key in ("primary", "secondary"):
            window = _dict(given.get(key))
            length, ends = _count(window.get("window_minutes")), _num(window.get("resets_at"))
            if ends is None and _num(window.get("resets_in_seconds")) is not None:
                ends = ts + (_num(window.get("resets_in_seconds")) or 0.0)
            reading = plan_limit("codex", scope, _short(given.get("plan_type"), 100), length,
                             _num(window.get("used_percent")), ends, ts)
            if reading is None:
                continue
            kept = self.limits.setdefault(reading["name"], [])
            if len(kept) > 1 and all((old["used"], old["resets_at"]) == (reading["used"], reading["resets_at"])
                                     for old in kept[-2:]):
                kept.pop()
            kept.append(reading)

    def _task_started(self, payload: Record, ts: Optional[float]) -> None:
        ident = _str(payload.get("turn_id")) or "%s:%s" % (self.ident, ts)
        self.turn = ident
        root = _str(payload.get("root_turn_id"))
        self.prompts.setdefault(ident, {
            "k": "prompt", "tool": "codex", "id": ident, "thread": self._thread_of(payload), "ts": ts,
            "origin": None, "root": root if root != ident else None, "text": None, "chars": 0, "command": None,
            "flags": [],
        })

    def _task_complete(self, payload: Record, ts: Optional[float]) -> None:
        turn = _str(payload.get("turn_id")) or self.turn
        error = payload.get("error")
        if isinstance(error, dict):
            error = error.get("type") or error.get("kind") or error.get("code") or error.get("message") or "error"
        self._event("%s:end" % (turn or "%s:%s" % (self.ident, ts)), payload, turn, ts, "turn_end",
                    _num(payload.get("duration_ms")), _short(error, 80))

    def _turn_aborted(self, payload: Record, ts: Optional[float]) -> None:
        turn = _str(payload.get("turn_id")) or self.turn
        self._event("%s:aborted" % (turn or "%s:%s" % (self.ident, ts)), payload, turn, ts, "interrupt",
                    _num(payload.get("duration_ms")), _short(payload.get("reason"), 80))

    def _compacted(self, payload: Record, ts: Optional[float]) -> None:
        self._event("%s:%s:compacted" % (self.ident, ts), payload, self.turn, ts, "compaction")

    def _user_message(self, payload: Record, ts: Optional[float]) -> None:
        if self.turn and isinstance(payload.get("message"), str):
            self.texts.setdefault(self.turn, payload["message"])

    def _item(self, payload: Record, ts: Optional[float]) -> None:
        item = _dict(payload.get("item"))
        kind, turn = item.get("type"), _str(payload.get("turn_id")) or self.turn
        if kind == "UserMessage":
            if turn:
                self.texts.setdefault(turn, _content_text(item.get("content")))
            return
        if kind == "SubAgentActivity":
            call, child = _str(item.get("id")), _str(item.get("agent_thread_id"))
            if call and child:
                self.children.setdefault("%s:%s" % (self.ident, call), child)
            return
        status = item.get("status")
        ident = "%s:%s" % (self._thread_of(payload), _str(item.get("id")) or "%s:tool_error" % ts)
        if status in _REFUSED:
            self._event(ident, payload, turn, ts, "denial", None, status)
            return
        failed = status == "failed"
        if kind == "CommandExecution":
            number, name = _num(item.get("exit_code")), "CommandExecution"
            failed = failed or bool(number)
        elif kind in ("McpToolCall", "DynamicToolCall"):
            number, name = None, _short(item.get("tool"), 100) or str(kind)
            failed = failed or bool(item.get("error"))
        else:
            return
        if failed:
            self._event(ident, payload, turn, ts, "tool_error", number, name)

    def _function_call(self, payload: Record, ts: Optional[float]) -> None:
        call = _str(payload.get("call_id"))
        if payload.get("name") != "spawn_agent" or call is None:
            return
        try:
            given = _dict(json.loads(payload.get("arguments") or "{}"))
        except (TypeError, ValueError, RecursionError):
            given = {}
        ident = "%s:%s" % (self.ident, call)
        self.spawns.setdefault(ident, {
            "k": "spawn", "tool": "codex", "id": ident, "thread": self.ident, "call": None, "prompt": self.turn,
            "ts": ts, "kind": "codex_agent", "agent_type": _str(given.get("agent_type")),
            "req_model": _str(given.get("model")), "req_effort": _str(given.get("reasoning_effort")),
            "background": None, "label": _short(given.get("task_name")), "run": None, "child": None, "status": None,
        })

    def finish(self) -> List[Record]:
        meta = self.meta or {}
        thread_spawn = _dict(_dict(_dict(meta.get("source")).get("subagent")).get("thread_spawn"))
        kind = _codex_kind(meta)
        for ident, record in self.prompts.items():
            # A main turn with no user message was started by the app: a schedule, a goal, a recovery.
            record["origin"] = "task" if kind != "main" else "human" if ident in self.texts else "auto"
            typed = self.texts.get(ident, "")
            record["chars"] = len(" ".join(typed.split()))
            record["text"] = _short(typed) if self.store_text and kind == "main" else None
        for ident, spawn in self.spawns.items():
            spawn["child"] = self.children.get(ident)
        own = _thread(
            "codex", self.ident, kind,
            parent=_str(meta.get("parent_thread_id")) or _str(thread_spawn.get("parent_thread_id")),
            agent_type=_str(meta.get("agent_role")) or _str(thread_spawn.get("agent_role")),
            label=_short(meta.get("agent_path")) or _short(thread_spawn.get("agent_path")),
            cwd=_str(meta.get("cwd")), branch=_str(_dict(meta.get("git")).get("branch")),
            entry=_str(meta.get("originator")), version=_str(meta.get("cli_version")),
            first_ts=self.first_ts, last_ts=self.last_ts)
        records = [own]
        for group in (self.prompts, self.calls or self.old_calls, self.spawns, self.events):
            records.extend(group.values())
        for readings in self.limits.values():
            records.extend(readings)
        return _stamp(records, None, self.first_ts)


def _rollout_id(path: str) -> str:
    """The thread id in a rollout file name, for a file whose first line is damaged."""
    name = os.path.basename(path).split(".jsonl")[0]
    match = re.match(r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-(.+)$", name)
    return match.group(1) if match else name


def _codex_kind(meta: Record) -> str:
    source, thread_source = meta.get("source"), meta.get("thread_source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    if thread_source == "guardian_review" or sub == "guardian" or _dict(sub).get("other") == "guardian":
        return "guardian"
    return "agent" if sub is not None or thread_source == "subagent" else "main"


# ---- Antigravity ------------------------------------------------------------------------------------------

_USER_REQUEST = re.compile(r"<USER_REQUEST>(.*?)(?:</USER_REQUEST>|$)", re.S)
_EFFORT_ENDING = re.compile(r"(.+)-(minimal|low|medium|high|xhigh|max)$")
_UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_SENDER = re.compile(r"\bsender=([\w-]*)")
# The words open a line of the tool result and an object or list follows. A result that only quotes them (a search
# hit, a file that holds them) is not such a step and must not use up a spawn.
_CREATED_HEAD = re.compile(r"^[ \t]*Created the following subagents?:\s*([{\[])", re.M)
_CREATED_ID = re.compile(r'\{[^{}]*?"conversationId"\s*:\s*"([^"]*)"')
_LIST_GAP = re.compile(r"[\s,]*")
_JSON = json.JSONDecoder()


def _named_conversation(match: Any) -> Optional[str]:
    """The conversation id that a match holds, or None when it holds anything else."""
    return _conversation(match.group(1) if match else None)


def _conversation(value: Any) -> Optional[str]:
    """The value when it is a conversation id, else None."""
    return value if isinstance(value, str) and _UUID.fullmatch(value) else None


def _created_agent(text: str, start: int) -> Tuple[Optional[str], Optional[int]]:
    """The conversation id in the JSON value at ``start``, and where the value ends: None when it is not JSON."""
    try:
        value, end = _JSON.raw_decode(text, start)
    except (ValueError, RecursionError):
        # The object can be cut off, or not quite JSON, after a readable id.
        return _named_conversation(_CREATED_ID.match(text, start)), None
    return _conversation(_dict(value).get("conversationId")), end


def _agent_calls(line: Record) -> Tuple[List[List[Record]], bool]:
    """Per invoke_subagent call, the argument dicts of the agents it starts; and whether no other tool was called."""
    calls = [_dict(call) for call in _list(line.get("tool_calls"))]
    groups: List[List[Record]] = []
    for call in calls:
        if call.get("name") == "invoke_subagent":
            args = _dict(call.get("args"))
            batch = args.get("Subagents")
            groups.append([_dict(item) for item in batch] if isinstance(batch, list) else [args])
    return groups, bool(groups) and len(groups) == len(calls)


class _OpenSpawns:
    """The spawns of a conversation whose agents are not known yet, grouped per invoke_subagent call."""

    def __init__(self) -> None:
        self.waiting: List[List[Record]] = []
        self.children: Set[str] = set()
        self.only_agents = False

    def add(self, groups: List[List[Record]], only_agents: bool) -> None:
        """Take the spawn groups of a model step; ``only_agents`` is True when no other tool was called."""
        for group in groups:
            if group:
                self.waiting.append(group)
        self.only_agents = only_agents and any(groups)

    def failed(self) -> None:
        # The error of a step names no tool. It is surely that of a spawn call when the model called nothing else.
        if self.waiting and self.only_agents:
            self.waiting.pop(0)

    def _take(self, child: Optional[str]) -> None:
        if child is not None and child in self.children:
            return
        # With no readable id the spawn is done too: the next id belongs to the next spawn.
        spawn = self.waiting[0].pop(0)
        if not self.waiting[0]:
            self.waiting.pop(0)
        spawn["child"] = child
        if child:
            self.children.add(child)

    def created(self, content: Any) -> None:
        """Give the agents that a tool step names to the open spawns, in order."""
        if not self.waiting:
            return
        text = _content_text(content)
        for head in _CREATED_HEAD.finditer(text):
            if not self.waiting:
                break
            if head.group(1) == "{":
                self._take(_created_agent(text, head.end() - 1)[0])
            else:
                self._take_list(text, head.end())

    def _take_list(self, text: str, start: int) -> None:
        """Give the agents of the list whose first entry is at ``start`` to the open spawns."""
        pos: Optional[int] = _LIST_GAP.match(text, start).end()
        first = True
        while self.waiting and pos is not None and (first or text[pos:pos + 1] not in ("]", "")):
            child, end = _created_agent(text, pos)
            self._take(child)
            pos = None if end is None else _LIST_GAP.match(text, end).end()
            first = False


class _AntigravityParser:
    """Turns the steps of one Antigravity conversation into records."""

    WANTED = None  # the logs are small, and nearly every line matters

    def __init__(self, conversation: str, entry: str, store_text: bool) -> None:
        self.conversation = conversation
        self.entry = entry
        self.store_text = store_text
        self.used = 0
        self.first_ts: Optional[float] = None
        self.last_ts: Optional[float] = None
        self.steps: Dict[Tuple[int, str], Tuple[int, Record]] = {}
        self.first_step: Optional[int] = None
        self.sender: Optional[str] = None

    def feed(self, line: Record) -> None:
        kind = {("PLANNER_RESPONSE", "MODEL"): "call", ("USER_INPUT", "USER_EXPLICIT"): "prompt",
                ("GENERIC", "MODEL"): "tool"}.get((str(line.get("type")), str(line.get("source"))))
        step = line.get("step_index")
        if isinstance(step, bool) or not isinstance(step, int):
            return
        if self.first_step is None or step <= self.first_step:
            self._first_step(step, line)
        if kind is None:
            return
        self.used += 1
        ts = _ts(line.get("created_at"))
        if ts is not None:
            self.first_ts = ts if self.first_ts is None else min(ts, self.first_ts)
            self.last_ts = ts if self.last_ts is None else max(ts, self.last_ts)
        total = sum(_count(line.get(key)) for key in ("input_tokens", "cache_read_tokens", "output_tokens"))
        known = self.steps.get((step, kind))
        if known is None or total >= known[0]:
            self.steps[(step, kind)] = (total, line)

    def _first_step(self, step: int, line: Record) -> None:
        """Note who sent the first step: the conversation of an agent begins with a message from its parent."""
        sender = None
        if line.get("type") == "SYSTEM_MESSAGE" and line.get("source") == "SYSTEM":
            sender = _named_conversation(_SENDER.search(_content_text(line.get("content"))))
        self.sender = sender or (self.sender if step == self.first_step else None)
        self.first_step = step

    def _call(self, ident: str, prompt: Optional[str], line: Record) -> Record:
        model, effort = _str(line.get("model")), None
        ending = _EFFORT_ENDING.match(model or "")
        if ending:
            model, effort = ending.groups()
        # Cache reads are not part of input_tokens: in real logs they are usually the larger number.
        return {
            "k": "call", "tool": "antigravity", "id": ident, "thread": self.conversation, "prompt": prompt,
            "ts": _ts(line.get("created_at")), "model": model, "req_model": None, "effort": effort,
            "in": _count(line.get("input_tokens")), "cr": _count(line.get("cache_read_tokens")), "cw": 0, "cw1h": 0,
            "out": _count(line.get("output_tokens")), "think": 0, "speed": None, "stop": None,
            "tools": len(_list(line.get("tool_calls"))), "skill": None,
        }

    def _prompt(self, ident: str, line: Record) -> Record:
        text = _content_text(line.get("content"))
        request = _USER_REQUEST.search(text)
        typed = request.group(1) if request else text
        return {
            "k": "prompt", "tool": "antigravity", "id": ident, "thread": self.conversation,
            "ts": _ts(line.get("created_at")), "origin": "human", "root": None,
            "text": _short(typed) if self.store_text else None, "chars": len(" ".join(typed.split())),
            "command": None, "flags": [],
        }

    def _spawn(self, call: str, n: int, prompt: Optional[str], ts: Optional[float], given: Record) -> Record:
        return {
            "k": "spawn", "tool": "antigravity", "id": "%s:%d" % (call, n), "thread": self.conversation, "call": call,
            "prompt": prompt, "ts": ts, "kind": "antigravity_agent", "agent_type": _short(given.get("TypeName")),
            "req_model": _short(given.get("Model")), "req_effort": None, "background": None,
            "label": _short(given.get("Role")), "run": None, "child": None, "status": None,
        }

    def finish(self) -> List[Record]:
        # A person typed in a conversation that has a prompt, so it is not that of an agent.
        parent = None if any(kind == "prompt" for _, kind in self.steps) else self.sender
        if parent == self.conversation:
            parent = None
        records = [_thread("antigravity", self.conversation, "agent" if parent else "main", parent=parent,
                           entry=self.entry, first_ts=self.first_ts, last_ts=self.last_ts)]
        prompt: Optional[str] = None
        open_spawns = _OpenSpawns()
        for (step, kind), (_, line) in sorted(self.steps.items(), key=lambda item: item[0]):
            ident = "%s:%d" % (self.conversation, step)
            if kind == "prompt":
                prompt = ident
                records.append(self._prompt(ident, line))
            elif kind == "call":
                call = self._call(ident, prompt, line)
                groups, only_agents = _agent_calls(line)
                spawn_groups: List[List[Record]] = []
                n = 0
                for group in groups:
                    made = []
                    for given in group:
                        made.append(self._spawn(ident, n, prompt, call["ts"], given))
                        n += 1
                    spawn_groups.append(made)
                records.append(call)
                for made in spawn_groups:
                    records.extend(made)
                open_spawns.add(spawn_groups, only_agents)
            elif line.get("status") == "DONE":
                open_spawns.created(line.get("content"))
            elif line.get("status") == "ERROR":
                open_spawns.failed()
                records.append(_event("antigravity", ident, self.conversation, prompt, _ts(line.get("created_at")),
                                      "tool_error"))
        return _stamp(records, None, self.first_ts)


# ---- definitions ------------------------------------------------------------------------------------------

_TOML_TOKEN = re.compile(r'"""(?:\\.|[^\\])*?"{3,5}|\'\'\'.*?\'{3,5}|"""|\'\'\''
                         r'|"(?:\\.|[^"\\\n])*"|\'[^\'\n]*\'|#[^\n]*', re.S)
_TOML_STRING = re.compile(r'"(?:\\.|[^"\\])*"|\'[^\']*\'')
_TOML_KEY = re.compile(r"[\"']?([A-Za-z0-9_-]+)[\"']?\s*=\s*(.*)$")
_YAML_KEY = re.compile(r"([A-Za-z0-9_-]+)[ \t]*:(?:[ \t]+(.*))?$")
_QUOTED = re.compile(r"([\"'])(.*?)\1\s*(?:#.*)?$")


def _scalar(value: Optional[str]) -> Optional[str]:
    """The text of a simple value: no comment, no surrounding quotes, None when empty."""
    value = (value or "").strip()
    quoted = _QUOTED.match(value)
    return _short(quoted.group(2) if quoted else re.split(r"(?:^|\s)#", value)[0], 100)


def _on_one_line(token: Any) -> str:
    """Rewrite one TOML token so that a file can be read line by line afterwards."""
    text = token.group()
    if text.startswith("#"):
        return ""
    if text.startswith(('"""', "'''")):
        return '"%s"' % " ".join(text[3:-3].split()).replace('"', "'").replace("\\", "/")
    return text


def _toml_keys(text: str, cut: bool, names: Sequence[str]) -> Dict[str, Optional[str]]:
    """Read the named top-level keys of a TOML file. Raise ValueError when its text cannot be followed."""
    opened = next((t.start() for t in _TOML_TOKEN.finditer(text) if t.group() in ('"""', "'''")), None)
    if opened is not None:
        if not cut:
            raise ValueError("a string has no end")
        text = text[:opened]
    found: Dict[str, Optional[str]] = {}
    depth = 0
    for line in _TOML_TOKEN.sub(_on_one_line, text).split("\n"):
        line = line.strip()
        if depth == 0:
            if line.startswith("["):
                break
            key = _TOML_KEY.match(line)
            if key and key.group(1) in names:
                found.setdefault(key.group(1), _scalar(key.group(2)))
            elif line and "=" not in line and not cut:
                raise ValueError("not a key and a value")
        bare = _TOML_STRING.sub("", line)
        depth = max(0, depth + sum(bare.count(c) for c in "[{") - sum(bare.count(c) for c in "]}"))
    return found


def _front_matter_keys(text: str, cut: bool, names: Sequence[str]) -> Dict[str, Optional[str]]:
    """Read the named keys between the first line ``---`` and the next one."""
    lines = [line.rstrip() for line in text.split("\n")]
    if lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("no front matter")
    found: Dict[str, Optional[str]] = {}
    inside: Optional[str] = None
    for line in lines[1:lines.index("---", 1)]:
        if inside is None:
            key = _YAML_KEY.match(line)
            if key and key.group(1) in names:
                found.setdefault(key.group(1), _scalar(key.group(2)))
        for quotes in ('"""', "'''"):
            if inside in (None, quotes) and line.count(quotes) % 2:
                inside = None if inside else quotes
                break
    return found


def _json_keys(text: str, cut: bool, names: Sequence[str]) -> Dict[str, Optional[str]]:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return {name: _short(data.get(name), 100) for name in names}


_KeyReader = Callable[[str, bool, Sequence[str]], Dict[str, Optional[str]]]  # (text, whether it was cut, key names)


class _Definitions(NamedTuple):
    """Where one tool keeps its definitions, and which keys say the model and the effort."""

    ending: str
    read_agent: _KeyReader
    agent_effort: str
    default_file: str
    read_default: _KeyReader
    default_effort: str


_DEFINITIONS = {
    "claude": _Definitions(".md", _front_matter_keys, "effort", "settings.json", _json_keys, "effortLevel"),
    "codex": _Definitions(".toml", _toml_keys, "model_reasoning_effort", "config.toml", _toml_keys,
                          "model_reasoning_effort"),
}


def _read_definition(path: str, read: _KeyReader, names: Sequence[str]) -> Tuple[Dict[str, Optional[str]], float]:
    mtime = os.stat(path).st_mtime
    if not os.path.isfile(path):
        raise OSError("not a file")
    with open(path, "rb") as handle:
        raw = handle.read(_DEFINITION_BYTES)
    cut = len(raw) == _DEFINITION_BYTES
    if cut:
        raw = raw[:raw.rfind(b"\n") + 1]  # a value on the cut line would be wrong
    return read(raw.decode("utf-8-sig", "replace").replace("\r\n", "\n"), cut, names), mtime


def _definitions(tool: str, root: str, warnings: List[str]) -> Iterator[Record]:
    """Yield what the user set as model and effort. No other key of these files may leave this function."""
    source = _DEFINITIONS.get(tool)
    if source is None:
        return
    folder = os.path.join(root, "agents")
    try:
        names = sorted(name for name in os.listdir(folder) if name.endswith(source.ending) and name[0] != ".")
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError:
        names = []
        warnings.append("definitions not read: %s" % _str(folder))
    files = [("agent", os.path.join(folder, name), name[:-len(source.ending)]) for name in names]
    default = os.path.join(root, source.default_file)
    if os.path.lexists(default):
        files.append(("default", default, "main"))
    for scope, path, name in files:
        effort_key = source.agent_effort if scope == "agent" else source.default_effort
        try:
            if scope == "agent":
                found, mtime = _read_definition(path, source.read_agent, ("name", "model", effort_key))
                name = found.get("name") or _short(name, 100) or "?"
            else:
                found, mtime = _read_definition(path, source.read_default, ("model", effort_key))
        except (OSError, ValueError, RecursionError):
            # The error text can quote the file, so the warning gives the path only.
            warnings.append("definition not read: %s" % _str(path))
            continue
        model, effort = found.get("model"), found.get(effort_key)
        if scope == "agent" or model or effort:
            yield {"k": "definition", "tool": tool, "id": "%s:%s" % (scope, name), "scope": scope, "name": name,
                   "model": model, "effort": effort, "path": _str(path), "mtime": mtime}


# ---- plan limits ------------------------------------------------------------------------------------------

_LIMIT_FILE_BYTES = 32 << 20
_WINDOWS = {300: "5 hours", 1440: "daily", 10080: "weekly", 43200: "monthly"}


def plan_limit(tool: str, scope: Optional[str], plan: Optional[str], window_min: int, used: Optional[float],
           resets_at: Optional[float], ts: float) -> Optional[Record]:
    """One reading, or None when it does not say how much is used until when."""
    if used is None or resets_at is None or window_min <= 0:
        return None
    ends = round(resets_at / 60.0) * 60.0  # the same end is given with some seconds of difference
    name = _WINDOWS.get(window_min, "%d minutes" % window_min) + (", " + scope if scope else "")
    return {"k": "limit", "tool": tool, "id": "%s:%d:%.3f" % (name, ends, ts), "name": name, "scope": scope,
            "plan": plan, "window_min": window_min, "used": used, "resets_at": ends, "ts": ts, "mirror": None,
            "src_ts": ts}


def _claude_limits(path: str, warnings: List[str]) -> Iterator[Record]:
    """Yield the last reading that Claude Code keeps. The file also holds account data: no other key may leave here."""
    try:
        with _open_regular(path) as handle:
            raw = handle.read(_LIMIT_FILE_BYTES + 1)
        if len(raw) > _LIMIT_FILE_BYTES:
            raise ValueError("too large")
        kept = _dict(_dict(json.loads(raw)).get("cachedUsageUtilization"))
    except (FileNotFoundError, NotADirectoryError):
        return
    except (Skip, OSError, ValueError, RecursionError):
        warnings.append("plan limits not read: %s" % _str(path))
        return
    ts, found = _num(kept.get("fetchedAtMs")), _dict(kept.get("utilization"))
    if ts is None:
        return
    for key, window_min in (("five_hour", 300), ("seven_day", 10080)):
        given = _dict(found.get(key))
        used = _num(given.get("utilization_precise"))
        reading = plan_limit("claude", None, None, window_min, _num(given.get("utilization")) if used is None else used,
                         _ts(given.get("resets_at")), ts / 1000.0)
        if reading is not None:
            yield reading
    for given in map(_dict, _list(found.get("limits"))):
        scope = _short(_dict(_dict(given.get("scope")).get("model")).get("display_name"), 100)
        if scope is None or given.get("group") != "weekly":
            continue
        used = _num(given.get("percent_precise"))
        reading = plan_limit("claude", scope, None, 10080, _num(given.get("percent")) if used is None else used,
                         _ts(given.get("resets_at")), ts / 1000.0)
        if reading is not None:
            yield reading


def _claude_state_file(home: Optional[str], root: str) -> str:
    """Claude Code keeps this file next to its settings folder, or inside it when the user moved that folder."""
    moved = home is None and bool(os.environ.get("CLAUDE_CONFIG_DIR"))
    return os.path.join(root if moved else os.path.dirname(root), ".claude.json")


# ---- the run ----------------------------------------------------------------------------------------------

class _Job(NamedTuple):
    path: str
    tool: str
    read: Callable[[_Lines], List[Record]]


def _walk(root: str, warnings: List[str]) -> Iterator[Tuple[str, str]]:
    """Yield (folder, file name) for every file under ``root``. A linked folder gives a warning, not its files."""
    def failed(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            warnings.append("folder not read: %s (%s)" % (_str(error.filename) or root, type(error).__name__))

    for folder, below, names in os.walk(root, onerror=failed):
        for name in below:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                warnings.append("folder not read: %s (symbolic link)" % _str(path))
        for name in names:
            yield folder, name


def _claude_jobs(root: str, store_text: bool, warnings: List[str]) -> Iterator[_Job]:
    root = os.path.join(root, "projects")
    for folder, name in _walk(root, warnings):
        path = os.path.join(folder, name)
        if name.endswith(".jsonl"):
            source = classify_claude(root, path)
            if source is not None:
                yield _Job(path, "claude", _transcript_reader(source, store_text))
        elif name.endswith(".json"):
            parts = os.path.relpath(path, root).split(os.sep)
            if len(parts) == 4 and parts[2] == "workflows":
                yield _Job(path, "claude", _run_reader(path, parts[1], parts[0]))


def _transcript_reader(source: ClaudeFile, store_text: bool) -> Callable[[_Lines], List[Record]]:
    def read(lines: _Lines) -> List[Record]:
        sidecar = source.path[:-len(".jsonl")] + ".meta.json"
        meta = {} if source.kind == "main" else _read_json(sidecar)
        return _parse(source.path, lines, lambda: _ClaudeParser(source, meta, store_text))
    return read


def _run_reader(path: str, session: str, project: str) -> Callable[[_Lines], List[Record]]:
    mirror = project if project.startswith("ssh-") else None
    return lambda lines: _run_records(path, session, mirror, lines)


def _codex_jobs(root: str, store_text: bool, warnings: List[str]) -> Iterator[_Job]:
    for top in ("sessions", "archived_sessions"):
        for folder, name in _walk(os.path.join(root, top), warnings):
            if name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst")):
                path = os.path.join(folder, name)
                yield _Job(path, "codex", _rollout_reader(path, store_text))


def _rollout_reader(path: str, store_text: bool) -> Callable[[_Lines], List[Record]]:
    return lambda lines: _parse(path, lines, lambda: _CodexParser(path, store_text))


def _antigravity_jobs(root: str, store_text: bool, warnings: List[str]) -> Iterator[_Job]:
    """Find one log per conversation. The folder also holds credentials, so no other file is opened or listed."""
    for entry in ("antigravity", "antigravity-cli"):
        brain = os.path.join(root, entry, "brain")
        try:
            conversations = os.listdir(brain)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as error:
            warnings.append("folder not read: %s (%s)" % (_str(brain), type(error).__name__))
            continue
        for conversation in conversations:
            parent = os.path.join(brain, conversation)
            generated = os.path.join(parent, ".system_generated")
            logs = os.path.join(generated, "logs")
            link = next((folder for folder in (parent, generated, logs) if os.path.islink(folder)), None)
            if link is not None:
                warnings.append("folder not read: %s (symbolic link)" % _str(link))
                continue
            # Both files hold every step. The files in chunks/ are the same bytes cut at a fixed size, often inside
            # a line, so they add nothing but damaged lines.
            for name in ("transcript_full.jsonl", "transcript.jsonl"):
                path = os.path.join(logs, name)
                try:
                    os.lstat(path)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as error:
                    warnings.append("folder not read: %s (%s)" % (_str(logs), type(error).__name__))
                    break
                yield _Job(path, "antigravity", _conversation_reader(path, conversation, entry, store_text))
                break


def _conversation_reader(path: str, conversation: str, entry: str,
                         store_text: bool) -> Callable[[_Lines], List[Record]]:
    ident = _str(conversation) or conversation
    return lambda lines: _parse(path, lines, lambda: _AntigravityParser(ident, entry, store_text))


def _roots(home: Optional[str]) -> Dict[str, str]:
    """The settings folder of each tool."""
    base = os.path.abspath(os.path.expanduser("~" if home is None else home))
    roots = {"claude": os.path.join(base, ".claude"), "codex": os.path.join(base, ".codex"),
             "antigravity": os.path.join(base, ".gemini")}
    if home is None:
        for tool, variable in (("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")):
            if os.environ.get(variable):
                roots[tool] = os.path.expanduser(os.environ[variable])
    return roots


def _read_job(job: _Job, since: float) -> Tuple[List[Record], Optional[Record]]:
    """Read one file. Return its records and its ``file`` record, or no ``file`` record when it is too old."""
    lines = _Lines()
    records: List[Record] = []
    size: Optional[int] = None
    mtime: Optional[float] = None
    skipped: Optional[str] = None
    try:
        status = os.lstat(job.path)
        size, mtime = status.st_size, status.st_mtime
        # A file that was copied here later can keep an old mtime. Its ctime is the time of the copy.
        if max(mtime, status.st_ctime) < since:
            return [], None
        records = job.read(lines)
    except Skip as reason:
        skipped = str(reason)
    except Exception as error:  # one bad file must not end the run
        skipped = type(error).__name__
    return records, {"k": "file", "tool": job.tool, "path": _str(job.path), "size": size, "mtime": mtime,
                     "lines": lines.lines, "bad_lines": lines.bad, "skipped": skipped}


def collect(since: float = 0.0, home: Optional[str] = None, tools: Sequence[str] = TOOLS,
            store_text: bool = True) -> Iterator[Record]:
    """Yield ``hello``, the definitions, the plan limits of Claude, the records of each transcript followed by its
    ``file`` record, then ``bye``.

    Transcripts last changed before ``since`` (epoch seconds) are left out. ``home`` replaces the user's home folder.
    """
    started = time.time()
    yield {"k": "hello", "schema": SCHEMA, "collector": VERSION, "host": socket.gethostname().split(".")[0],
           "now": started, "py": platform.python_version(), "since": float(since)}
    warnings: List[str] = []
    roots = _roots(home)
    files = total = 0
    for tool in TOOLS:
        if tool in tools:
            for record in _definitions(tool, roots[tool], warnings):
                yield record
                total += 1
    if "claude" in tools:
        for record in _claude_limits(_claude_state_file(home, roots["claude"]), warnings):
            yield record
            total += 1
    for tool, find in (("claude", _claude_jobs), ("codex", _codex_jobs), ("antigravity", _antigravity_jobs)):
        if tool not in tools:
            continue
        for job in sorted(find(roots[tool], store_text, warnings), key=lambda job: job.path):
            records, summary = _read_job(job, since)
            if summary is None:
                continue
            yield from records
            yield summary
            files += 1
            total += len(records)
    yield {"k": "bye", "files": files, "records": total, "warnings": warnings, "elapsed": time.time() - started}


def _tool_list(text: str) -> Tuple[str, ...]:
    names = tuple(name.strip() for name in text.split(",") if name.strip())
    if not names or any(name not in TOOLS for name in names):
        raise argparse.ArgumentTypeError("expected a comma-separated list of: " + ", ".join(TOOLS))
    return names


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Print the records as JSON lines on stdout."""
    parser = argparse.ArgumentParser(prog="collector", description="Print agent usage records as JSON lines.")
    parser.add_argument("--since", type=float, default=0.0, help="leave out files changed before this epoch time")
    parser.add_argument("--home", help="read this home folder instead of the user's")
    parser.add_argument("--tools", type=_tool_list, default=TOOLS, help=",".join(TOOLS))
    parser.add_argument("--no-text", action="store_true", help="leave out prompt text")
    args = parser.parse_args(argv)
    encode = json.JSONEncoder(separators=(",", ":"), ensure_ascii=True).encode
    try:
        for record in collect(args.since, args.home, args.tools, not args.no_text):
            sys.stdout.write(encode(record) + "\n")
            if record["k"] in ("hello", "file", "bye"):
                sys.stdout.flush()
    except BrokenPipeError:
        # The reader is gone. Point stdout at nothing, or the interpreter fails when it flushes at exit.
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, sys.stdout.fileno())
        finally:
            os.close(null)
    return 0


if __name__ == "__main__":
    sys.exit(main())
