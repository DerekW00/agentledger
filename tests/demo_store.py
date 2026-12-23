"""Fill a store with an invented data set: two machines, three tools, 30 days.

    python3 tests/demo_store.py /tmp/agentledger-demo
    AGENTLEDGER_HOME=/tmp/agentledger-demo python3 -m agentledger serve

The records go through ``store.ingest``, ``prices.load_prices`` and ``derive.derive``, like those of a real sync. The
store is marked as a demo, so the server never syncs it.
"""
from __future__ import annotations

import _path  # noqa: F401

import random
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from agentledger import config, derive, prices, store

MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0
LOCAL, REMOTE = "laptop", "buildbox"
UNPRICED_MODEL = "example-model-1"
REMOTE_ERROR = "unreachable: ssh: connect to host buildbox port 22: Operation timed out"

OPUS, SONNET, HAIKU, FABLE = "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"
SOL, ASTRA, LUNA = "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6-luna"
NEON, HYDROGEN = "gemini-4-neon", "gemini-4-hydrogen"

LONG_BRANCH = "alex/rework-invoice-export-so-that-large-accounts-do-not-time-out"
LONG_PATH = ("/home/alex/work/customers/archive/2026/fourth-quarter/shared-services/billing-platform/packages/"
             "invoice-export-worker")
TASKS: Dict[str, List[Tuple[str, Optional[str], int]]] = {  # folder, branch, pull request number (0: none)
    LOCAL: [
        ("/home/alex/proj/shop", "alex/checkout-retries", 101), ("/home/alex/proj/shop", "alex/cart-totals", 104),
        ("/home/alex/proj/shop", "main", 0), ("/home/alex/proj/docs-site", "alex/search-index", 0),
        (LONG_PATH, LONG_BRANCH, 117), ("/home/alex/proj/tools", None, 0),
    ],
    REMOTE: [
        ("/home/alex/ci/shop", "alex/flaky-tests", 109), ("/home/alex/ci/shop", "alex/build-cache", 112),
        ("/home/alex/ci/images", "main", 0),
    ],
}
TITLES = (
    "Retry failed checkout payments", "Fix rounding in cart totals", "Speed up the search index build",
    "Find the flaky order test", "Split the build cache by target", "Upgrade the base image",
    "Write the export worker", "Review the retry change", "Plan the settings page", "Clean up unused flags",
)
PROMPTS = (
    "add a retry with backoff to the payment client and test it", "why does the total differ by one cent?",
    "run the tests and fix what fails", "review this change for race conditions",
    "split this module, it does two things", "write a short plan first, then wait for my answer",
    "make the export stream its rows instead of loading them all", "update the docs for the new flag",
    "find every caller of the old function and move it to the new one", "open a pull request for this branch",
)
CORRECTIONS = ("no, keep the old behavior for guests", "that's not what I asked, only change the test")

# type, model, effort, first request size, weight. The model None means: the model of the parent.
AGENTS = {
    "claude": (("searcher", HAIKU, "low", 14_000, 6), ("reader", SONNET, "medium", 22_000, 5),
               ("builder", None, "high", 31_000, 3), ("reviewer", OPUS, "high", 38_000, 3),
               (None, None, None, 18_000, 1)),
    "codex": (("explorer", LUNA, "medium", 16_000, 3), ("reviewer", ASTRA, "high", 40_000, 1)),
}
BUILDER_CHANGED, DEFAULT_SET = 12, 8  # days ago
FIRST_SEEN = 31


class _Clock:
    """Stands in for the ``time`` module of ``store``, so that an ingest can happen in the past."""

    def __init__(self, now: float) -> None:
        self._now = now

    def time(self) -> float:
        return self._now


class _Generator:
    """Makes the records of one machine."""

    def __init__(self, machine: str, now: float, seed: int) -> None:
        self.machine = machine
        self.now = now
        self.random = random.Random(seed)
        self.records: List[Dict[str, Any]] = []
        self._next = 0
        self._prompt = ""

    def id(self, prefix: str) -> str:
        self._next += 1
        return "%s_%s_%05d" % (prefix, self.machine, self._next)

    def add(self, record: str, **values: Any) -> None:
        self.records.append(dict({"k": record, "src_ts": self.now - 40 * DAY}, **values))

    def event(self, kind: str, tool: str, thread: str, prompt: str, ts: float, **values: Any) -> None:
        self.add("event", tool=tool, id=self.id("event"), type=kind, thread=thread, prompt=prompt, ts=ts, **values)

    def call(self, tool: str, thread: str, prompt: Optional[str], ts: float, model: str, effort: Optional[str],
             cached: int, fresh: int, out: int, **values: Any) -> None:
        tokens = {"cr": cached, "out": out, "think": int(out * self.random.uniform(0.1, 0.5))}
        if tool == "claude":
            tokens.update({"in": 4, "cw1h" if values.pop("hour", False) else "cw": fresh})
        else:
            tokens["in"] = fresh
            tokens["think"] = 0 if tool == "antigravity" else tokens["think"]
        self.add("call", tool=tool, id=self.id("msg"), thread=thread, prompt=prompt, ts=ts, model=model, effort=effort,
                 tools=self.random.randint(0, 3), stop="tool_use", **dict(tokens, **values))

    def session(self, tool: str, start: float, end: float) -> None:
        """One main thread with its turns, agents and events. Nothing starts at or after ``end``."""
        rnd = self.random
        thread = self.id("session")
        cwd, branch, number = rnd.choice(TASKS[self.machine])
        if tool == "antigravity":
            cwd, branch, number = None, None, 0
        self.add("thread", tool=tool, id=thread, kind="main", cwd=cwd, branch=branch, title=rnd.choice(TITLES),
                 entry={"claude": rnd.choice(("cli", "desktop")), "codex": "codex_cli", "antigravity": "ide"}[tool],
                 version="1.0.0")
        model, effort = self._lead(tool, start)
        ts, context = start, 0
        for index in range(rnd.randint(1, 7)):
            if ts >= end:
                break
            before = ts
            if index and rnd.random() < 0.08:
                model, effort = self._lead(tool, start)
                context = -context
            ts, context = self._turn(tool, thread, ts, end, model, effort, context, bool(index))
            if number and rnd.random() < 0.12:
                self.event("pr_link", tool, thread, self._prompt, ts, n=number,
                           s="https://git.example.com/alex/shop/pull/%d" % number)
            ts += rnd.choice((40, 200, 200, 420, 420, 900, 4200)) * rnd.uniform(0.6, 1.4)
            if ts - before > HOUR:
                context = -context

    def _lead(self, tool: str, ts: float) -> Tuple[str, Optional[str]]:
        rnd = self.random
        if tool == "codex":
            return rnd.choice(((SOL, "high"), (SOL, "high"), (SOL, "medium"), (ASTRA, "xhigh")))
        if tool == "antigravity":
            return rnd.choice(((NEON, "high"), (HYDROGEN, "low"), (UNPRICED_MODEL, None)))
        if self.now - ts < DEFAULT_SET * DAY:
            return rnd.choice(((OPUS, "high"),) * 7 + ((FABLE, "xhigh"), (FABLE, "high"), (SONNET, "medium")))
        return rnd.choice(((OPUS, "high"), (OPUS, "xhigh"), (FABLE, "high"), (SONNET, "high"), (SONNET, "medium")))

    def _turn(self, tool: str, thread: str, ts: float, end: float, model: str, effort: Optional[str], context: int,
              later: bool) -> Tuple[float, int]:
        """One prompt and what it causes. A negative ``context`` means: the cache of that size is gone."""
        rnd = self.random
        prompt = self._prompt = self.id("prompt")
        flags = ["workflow_keyword"] if tool == "claude" and rnd.random() < 0.05 else []
        text = rnd.choice(CORRECTIONS) if later and rnd.random() < 0.08 else rnd.choice(PROMPTS)
        command = rnd.choice(("/review", "/plan", "/ship")) if tool == "claude" and rnd.random() < 0.1 else None
        self.add("prompt", tool=tool, id=prompt, thread=thread, ts=ts, origin="human", text=text, chars=len(text),
                 command=command, flags=flags)
        start, lost = ts, context < 0
        context = abs(context)
        speed = "fast" if tool == "claude" and model == OPUS and rnd.random() < 0.03 else None
        with_skill = tool == "claude" and rnd.random() < 0.15
        skill = rnd.choice(("test-first", "write-docs", "debugging")) if with_skill else None
        if skill:
            self.event("skill", tool, thread, prompt, ts + 1, s=skill)
        for _ in range(rnd.randint(2, 14)):
            if context > 330_000:
                self.event("compaction", tool, thread, prompt, ts + 1, n=context, s="auto")
                context, lost = 45_000, True
            fresh = rnd.randint(18_000, 34_000) if not context else rnd.randint(600, 9_000)
            cached, fresh = (0, context + fresh) if lost else (context, fresh)
            ts += rnd.uniform(6, 45)
            if ts >= end:
                break
            self.call(tool, thread, prompt, ts, model, effort, cached, fresh, rnd.randint(150, 2_600), speed=speed,
                      skill=skill, hour=rnd.random() < 0.3)
            context, lost = cached + fresh, False
            if rnd.random() < 0.05:
                self.event("tool_error", tool, thread, prompt, ts, s="Bash")
            if tool in AGENTS and rnd.random() < 0.09:
                self._agent(tool, thread, prompt, ts, model, effort)
        if flags:
            self._workflow(thread, prompt, ts, model)
        if rnd.random() < 0.05:
            self.event("interrupt", tool, thread, prompt, ts)
        elif tool != "antigravity":
            self.event("turn_end", tool, thread, prompt, ts, n=(ts - start) * 1000)
        return ts, context

    def _agent(self, tool: str, parent: str, prompt: str, ts: float, lead: str, lead_effort: Optional[str]) -> None:
        rnd = self.random
        kinds = AGENTS[tool]
        name, model, effort, first, _ = rnd.choices(kinds, [kind[-1] for kind in kinds])[0]
        requested = None
        if name == "builder":
            old = self.now - ts > BUILDER_CHANGED * DAY
            model, effort = (SONNET, "high") if old else (OPUS, "medium")
            if rnd.random() < 0.25:
                model = requested = FABLE
        elif name == "reader" and rnd.random() < 0.12:
            model = OPUS  # not what the definition says, and nobody asked for it
        elif name == "searcher" and rnd.random() < 0.06:
            effort = "high"
        spawn, child = self.id("toolu"), self.id("agent")
        label = "%s: %s" % (name or "helper", rnd.choice(("look for callers", "check the tests", "read the module")))
        self.add("spawn", tool=tool, id=spawn, thread=parent, prompt=prompt, ts=ts,
                 kind="agent" if tool == "claude" else "codex_agent", agent_type=name, req_model=requested,
                 background=int(rnd.random() < 0.3), label=label, child=child,
                 status=rnd.choices(("completed", "failed"), (24, 1))[0])
        self._child(tool, child, parent, prompt, ts, model or lead, effort or lead_effort, first, kind="agent",
                    spawn=spawn, agent_type=name, label=label)

    def _child(self, tool: str, thread: str, parent: str, prompt: str, ts: float, model: str, effort: Optional[str],
               first: int, **facts: Any) -> None:
        self.add("thread", tool=tool, id=thread, parent=parent, **facts)
        context = 0
        for _ in range(self.random.randint(2, 12)):
            fresh = self.random.randint(800, 7_000) if context else int(first * self.random.uniform(0.7, 1.6))
            ts += self.random.uniform(3, 25)
            if ts >= self.now:
                break
            self.call(tool, thread, prompt, ts, model, effort, context, fresh, self.random.randint(100, 1_500))
            context += fresh

    def _workflow(self, thread: str, prompt: str, ts: float, lead: str) -> None:
        run, agents = self.id("run"), self.random.randint(4, 9)
        name = self.random.choice(("review-all-changes", "find-dead-code"))
        self.add("spawn", tool="claude", id=self.id("toolu"), thread=thread, prompt=prompt, ts=ts, kind="workflow",
                 label=name, run=run, status="completed", background=1)
        self.add("run", tool="claude", id=run, thread=thread, name=name, status="completed", agents=agents,
                 duration_ms=self.random.randint(200, 1500) * 1000, start_ts=ts)
        for index in range(agents):
            self._child("claude", self.id("agent"), thread, prompt, ts + index, SONNET if index else lead, "medium",
                        25_000, kind="workflow_agent", run=run, agent_type="reader" if index else None,
                        phase="read" if index else "judge", label="part %d" % (index + 1))


def _definition(tool: str, name: str, model: Optional[str], effort: Optional[str], mtime: float) -> Dict[str, Any]:
    scope = "default" if name == "main" else "agent"
    path = "/home/alex/.%s/%s" % (tool, "settings" if scope == "default" else "agents/" + name)
    return {"k": "definition", "tool": tool, "id": "%s:%s" % (scope, name), "scope": scope, "name": name,
            "model": model, "effort": effort, "path": path, "mtime": mtime}


def _definitions(now: float, at: float) -> List[Dict[str, Any]]:
    """The definitions on the laptop at time ``at``. The other machine has none."""
    old = now - 60 * DAY
    found = [
        _definition("claude", "searcher", "haiku", "low", old),
        _definition("claude", "reader", "sonnet", "medium", old),
        _definition("claude", "reviewer", "opus", None, old), _definition("claude", "planner", "inherit", None, old),
        _definition("codex", "explorer", LUNA, "medium", old), _definition("codex", "main", SOL, "high", old),
    ]
    changed = now - BUILDER_CHANGED * DAY
    found.append(_definition("claude", "builder", "sonnet", "high", old) if at < changed
                 else _definition("claude", "builder", "opus", "medium", changed))
    if at >= now - DEFAULT_SET * DAY:
        found.append(_definition("claude", "main", "opus[1m]", "high", now - DEFAULT_SET * DAY))
    return found


def _limits(now: float) -> List[Dict[str, Any]]:
    """Plan readings: past weeks and the current one. Claude's all-model limit runs ahead of its time."""
    week, found = 7 * DAY, []
    for tool, scope, plan, left, now_used, past in (
            ("codex", None, "pro", 2.5, 41.0, (88.0, 63.0, 72.0)),
            ("claude", None, None, 3.0, 74.0, (91.0, 100.0)), ("claude", "Fable", None, 3.0, 22.0, (35.0, 48.0)),
            ("antigravity", "Gemini", None, 4.5, 28.0, (52.0,))):
        for back, used in enumerate((now_used,) + past):
            ends = round((now + left * DAY - back * week) / 60.0) * 60.0
            last = min(now - 4 * MINUTE, ends - HOUR)
            for step in range(8, -1, -1):
                ts = last - step * (last - ends + week) / 9
                name = "weekly" + (", " + scope if scope else "")
                found.append({"k": "limit", "tool": tool, "id": "%s:%d:%.3f" % (name, ends, ts), "name": name,
                              "scope": scope, "plan": plan, "window_min": 10080,
                              "used": round(used * (9 - step) / 9, 1), "resets_at": ends, "ts": ts,
                              "mirror": None, "src_ts": ts})
    return found


def _ingest(conn: sqlite3.Connection, machine: str, records: List[Dict[str, Any]], at: float) -> None:
    hello = {"k": "hello", "schema": store.RECORD_SCHEMA, "collector": "demo", "now": at, "py": "3.12.0"}
    with mock.patch.object(store, "time", _Clock(at)):
        result = store.ingest(conn, machine, [hello] + records + [{"k": "bye", "files": 0, "warnings": []}])
    if not result.complete or result.warnings:
        raise RuntimeError("the demo records were not stored: %s" % result.warnings)


def _files(machine: str) -> List[Dict[str, Any]]:
    tools = ("claude", "codex", "antigravity") if machine == LOCAL else ("claude", "codex")
    files = [{"k": "file", "tool": tool, "path": "/home/alex/.%s/log-%03d.jsonl" % (tool, index), "size": 90_000,
              "mtime": 1.0, "lines": 180 + index, "bad_lines": int(index == 7)}
             for tool in tools for index in range(40)]
    if machine == REMOTE:
        files[-1].update(skipped="no zstd support", lines=0)
    return files


def build(conn: sqlite3.Connection, now: Optional[float] = None, sessions_per_day: float = 5.0) -> None:
    """Fill ``conn``. The same ``now`` gives the same data."""
    now = time.time() if now is None else now
    remote_end = now - 2.2 * DAY
    for back in (FIRST_SEEN, BUILDER_CHANGED, DEFAULT_SET):
        _ingest(conn, LOCAL, _definitions(now, now - back * DAY), now - back * DAY)
    for machine, end, seed in ((LOCAL, now - 4 * MINUTE, 7), (REMOTE, remote_end, 11)):
        made = _Generator(machine, end, seed)
        share = 1.0 if machine == LOCAL else 0.5
        tools = ("claude",) * 6 + ("codex",) * 3 + (("antigravity",) if machine == LOCAL else ())
        for back in range(30):
            quiet = 0.35 if time.gmtime(now - back * DAY).tm_wday >= 5 else 1.0
            for _ in range(max(1, round(sessions_per_day * share * quiet * made.random.uniform(0.6, 1.4)))):
                start = now - back * DAY - made.random.uniform(0.2, 10) * HOUR
                if start < end:
                    made.session(made.random.choice(tools), start, end)
        definitions = _definitions(now, now) if machine == LOCAL else []
        _ingest(conn, machine, made.records + _files(machine) + definitions
                + (_limits(now) if machine == LOCAL else []), end)
    prices.load_prices(conn)
    derive.derive(conn)
    _machine(conn, LOCAL, "local", None, now - 4 * MINUTE, now - 4 * MINUTE, "ok")
    _machine(conn, REMOTE, "ssh", REMOTE, remote_end, now - 9 * MINUTE, REMOTE_ERROR)
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('demo', '1')")
    conn.commit()


def _machine(conn: sqlite3.Connection, name: str, kind: str, target: Optional[str], ok_at: float, try_at: float,
             status: str) -> None:
    """``sync.sync`` writes this row, and it has no public function for it."""
    conn.execute("INSERT OR REPLACE INTO machines (name, kind, target, last_try_at, last_ok_at, last_status, "
                 "remote_now, collector, py) VALUES (?, ?, ?, ?, ?, ?, ?, 'demo', '3.12.0')",
                 (name, kind, target, try_at, ok_at, status, ok_at))


def create(folder: Path, now: Optional[float] = None, sessions_per_day: float = 5.0) -> Path:
    """Write ``ledger.db`` and ``config.ini`` into ``folder``. Return the store file. Refuses a store that is there."""
    folder = Path(folder)
    db_file = folder / "ledger.db"
    if db_file.exists():
        raise FileExistsError("%s exists: give an empty folder" % db_file)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.ini").write_text("[%s]\nlocal_name = %s\n" % (config.APP, LOCAL), encoding="utf-8")
    conn = store.connect(db_file)
    try:
        build(conn, now, sessions_per_day)
    finally:
        conn.close()
    return db_file


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 tests/demo_store.py FOLDER")
    try:
        print("Wrote %s" % create(Path(sys.argv[1])))
    except FileExistsError as error:
        sys.exit(str(error))
