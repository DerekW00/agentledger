"""Write an invented home folder with transcripts of the three tools. Every value in it is made up."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any, Dict, Iterable, List, Optional

BASE = 1767607200.0  # 2026-01-05T10:00:00Z
CWD = "/home/alex/proj"
PROJECT = "-home-alex-proj"
MIRROR = "ssh-0123456789abcdef-home-alex-proj"

SESSION_1 = "11111111-1111-4111-8111-111111111111"
SESSION_2 = "22222222-2222-4222-8222-222222222222"
AGENT = "agent0001"
WORKFLOW_AGENT = "agent0002"
RUN = "wf_0001"

CODEX_MAIN = "33333333-3333-4333-8333-333333333333"
CODEX_CHILD = "44444444-4444-4444-8444-444444444444"
CODEX_OLD = "55555555-5555-4555-8555-555555555555"
CONVERSATION = "66666666-6666-4666-8666-666666666666"
AGENTS_CONVERSATION = "77777777-7777-4777-8777-777777777777"  # starts the two agents below
AGENT_CONVERSATION = "88888888-8888-4888-8888-888888888888"
AGENT_WITHOUT_LOG = "99999999-9999-4999-8999-999999999999"

# Invented values under keys that the collector must not read.
SECRETS = ("invented-secret-alpha", "invented-secret-beta", "invented-secret-gamma", "invented-secret-delta")


def iso(ts: float) -> str:
    """Epoch seconds as the UTC text that both tools write."""
    millis = int(round(ts * 1000))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(millis // 1000)) + ".%03dZ" % (millis % 1000)


def write_lines(path: str, lines: Iterable[Any], mtime: float = BASE + 3600) -> str:
    """Write a JSONL file. A ``bytes`` item is written as it is; everything else as compact JSON."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        for line in lines:
            raw = line if isinstance(line, bytes) else json.dumps(line, separators=(",", ":")).encode("utf-8")
            handle.write(raw + b"\n")
    os.utime(path, (mtime, mtime))
    return path


def write_text(path: str, text: str, mtime: float = BASE + 3600) -> str:
    """Write a text file as it is."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.utime(path, (mtime, mtime))
    return path


def write_json(path: str, data: Any, mtime: float = BASE + 3600) -> str:
    """Write one JSON document."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.utime(path, (mtime, mtime))
    return path


def usage(inp: int, out: int, cr: int = 0, cw5m: int = 0, cw1h: int = 0, think: int = 0,
          **extra: Any) -> Dict[str, Any]:
    """A ``message.usage`` object."""
    return dict({
        "input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cw5m + cw1h,
        "cache_creation": {"ephemeral_5m_input_tokens": cw5m, "ephemeral_1h_input_tokens": cw1h},
        "output_tokens_details": {"thinking_tokens": think},
    }, **extra)


class Claude:
    """Builds the lines of one Claude Code transcript. ``at`` is in seconds after ``BASE``."""

    def __init__(self, session: str, agent: Optional[str] = None, entry: str = "cli") -> None:
        self.common = {"sessionId": session, "cwd": CWD, "version": "9.9.1", "gitBranch": "feature-x",
                       "entrypoint": entry, "isSidechain": agent is not None}
        if agent:
            self.common["agentId"] = agent
        self.session = session
        self.lines: List[Any] = []

    def add(self, kind: str, at: float, **fields: Any) -> Dict[str, Any]:
        """Append one line and return it, so that a test can change it."""
        uuid = "%s-line-%03d" % (self.common.get("agentId") or self.session[:8], len(self.lines) + 1)
        line = dict(self.common, type=kind, uuid=uuid, timestamp=iso(BASE + at), **fields)
        self.lines.append(line)
        return line

    def user(self, at: float, prompt: Optional[str], content: Any, origin: Any = None, **fields: Any) -> Dict[str, Any]:
        """A user line. ``origin`` is the kind; None leaves the key out."""
        if origin is not None:
            fields["origin"] = {"kind": origin}
        if prompt is not None:
            fields["promptId"] = prompt
        return self.add("user", at, message={"role": "user", "content": content}, **fields)

    def result(self, at: float, prompt: str, tool_use_id: str, error: bool = False, **fields: Any) -> Dict[str, Any]:
        """A tool result line."""
        block = {"type": "tool_result", "tool_use_id": tool_use_id, "content": "text"}
        if error:
            block["is_error"] = True
        return self.user(at, prompt, [block], **fields)

    def assistant(self, at: float, ident: str, use: Dict[str, Any], content: Optional[List[Any]] = None,
                  model: str = "claude-opus-5-6", stop: Optional[str] = "end_turn", **fields: Any) -> Dict[str, Any]:
        """An assistant line."""
        fields.setdefault("requestedModel", "opus")
        fields.setdefault("effort", "high")
        message = {"id": ident, "model": model, "role": "assistant", "stop_reason": stop, "usage": use,
                   "content": content if content is not None else [{"type": "text", "text": "ok"}]}
        return self.add("assistant", at, message=message, **fields)

    def bare(self, kind: str, **fields: Any) -> Dict[str, Any]:
        """A line with no uuid and no timestamp, such as a title."""
        line = dict({"type": kind, "sessionId": self.session}, **fields)
        self.lines.append(line)
        return line


def tool_use(ident: str, name: str, /, **given: Any) -> Dict[str, Any]:
    """A tool_use content block."""
    return {"type": "tool_use", "id": ident, "name": name, "input": given}


def notification(task: str, status: Optional[str], tool_use_id: Optional[str] = None, result: str = "ok") -> str:
    """The text that reports on a background task."""
    parts = ["<task-notification>", "<task-id>%s</task-id>" % task]
    if tool_use_id:
        parts.append("<tool-use-id>%s</tool-use-id>" % tool_use_id)
    if status:
        parts.append("<status>%s</status>" % status)
    return "\n".join(parts + ["<summary>Agent ended</summary>", "<result>%s</result>" % result,
                              "</task-notification>"])


def _session_1() -> List[Any]:
    t = Claude(SESSION_1)
    t.bare("mode", mode="normal")
    # The session starts on another branch than the one it works on.
    first = t.user(0, "prompt-0001", "<system-reminder>be brief</system-reminder>\nFix   the parser\nplease", "human")
    first["gitBranch"] = "main"
    t.add("attachment", 0, attachment={"type": "workflow_keyword_request"})
    t.assistant(5, "msg_0001", usage(10, 1, cr=1000, cw1h=500), stop=None)
    t.assistant(6, "msg_0001", usage(10, 80, cr=1000, cw1h=500, think=30), stop="tool_use", content=[tool_use(
        "toolu_agent1", "Agent", description="Look for callers", prompt="Find them", subagent_type="explorer",
        model="sonnet", effort="low")])
    t.result(7, "prompt-0001", "toolu_agent1", toolUseResult={
        "status": "async_launched", "isAsync": True, "agentId": AGENT, "description": "Look for callers"})
    t.assistant(10, "msg_0002", usage(5, 40, cr=1500, cw5m=200), stop="tool_use",
                content=[tool_use("toolu_bash1", "Bash", command="make test")])
    t.result(12, "prompt-0001", "toolu_bash1", error=True)
    t.assistant(15, "msg_0003", usage(6, 60, cr=1700, cw5m=100))
    t.bare("ai-title", aiTitle="Parser work")
    t.bare("custom-title", customTitle="Fix the parser")
    # A line type that is not read, with an assistant line quoted inside it.
    t.bare("api-request-blob", blob={"type": "assistant", "message": {"id": "msg_blob"}})
    t.add("system", 100, subtype="compact_boundary",
          compactMetadata={"trigger": "auto", "preTokens": 150000, "postTokens": 9000})
    t.user(101, "prompt-0001", "Summary of the work so far", isCompactSummary=True)
    t.user(200, "prompt-0002", "<command-message>review</command-message>\n<command-name>/review</command-name>\n"
                               "<command-args>the last change</command-args>", "human")
    t.user(200, "prompt-0002", [{"type": "text", "text": "Instructions of the command"}], isMeta=True)
    t.add("attachment", 200, attachment={"type": "ultra_effort_enter", "reminderType": "full"})
    t.assistant(205, "msg_0004", usage(8, 90, cr=2000, speed="fast"), stop="tool_use", attributionSkill="review",
                content=[tool_use("toolu_skill1", "Skill", skill="review"),
                         tool_use("toolu_wf1", "Workflow", script="invented")])
    t.result(206, "prompt-0002", "toolu_wf1", toolUseResult={
        "status": "async_launched", "runId": RUN, "workflowName": "review-all", "taskId": "task1"})
    t.user(210, "prompt-0002", [{"type": "text", "text": "[Request interrupted by user]"}], interruptedByCancel=True)
    t.user(300, "prompt-0003", "<system-reminder>state changed</system-reminder>", isMeta=True)
    t.user(300, "prompt-0003", notification(AGENT, "completed", "toolu_agent1"), "task-notification",
           turnPromptId="prompt-0001")
    t.add("attachment", 304, attachment={"type": "queued_command", "commandMode": "task-notification",
                                         "prompt": notification("task1", "stopped")})
    t.assistant(305, "msg_0005", usage(3, 20, cr=2500))
    t.add("system", 306, subtype="api_error", error={"message": "Connection error"}, retryAttempt=1, maxRetries=10)
    t.bare("pr-link", prNumber=7, prRepository="alex/proj", prUrl="https://git.example/alex/proj/pull/7",
           timestamp=iso(BASE + 307))
    t.add("system", 308, subtype="turn_duration", durationMs=8000)
    t.bare("cost-state", totalCostUSD=1.0)
    t.bare("cost-state", totalCostUSD=1.25)
    return t.lines


def _session_2(first: List[Any]) -> List[Any]:
    """A session that starts from a copy of the first lines of session 1."""
    end = next(i for i, line in enumerate(first) if line["type"] == "ai-title")
    t = Claude(SESSION_2)
    t.user(1000, "prompt-0004", "Try another way", "human")
    t.assistant(1005, "msg_0006", usage(4, 30, cr=1800), model="claude-sonnet-5-6", effort="medium")
    return first[:end] + t.lines


def _agent_lines(agent: str, message: str, at: float) -> List[Any]:
    t = Claude(SESSION_1, agent=agent)
    t.user(at, "prompt-0001", "Find them")
    t.assistant(at + 1, message, usage(20, 25, cw5m=3000), model="claude-sonnet-5-6", effort="low")
    return t.lines


class Codex:
    """Builds the lines of one Codex rollout."""

    def __init__(self, thread: str) -> None:
        self.thread = thread
        self.lines: List[Any] = []

    def add(self, kind: str, at: float, **payload: Any) -> Dict[str, Any]:
        """Append one line and return it."""
        line = {"timestamp": iso(BASE + at), "ordinal": len(self.lines), "type": kind, "payload": payload}
        self.lines.append(line)
        return line

    def event(self, kind: str, at: float, **payload: Any) -> Dict[str, Any]:
        """An ``event_msg`` line."""
        return self.add("event_msg", at, type=kind, **payload)

    def meta(self, at: float, **payload: Any) -> Dict[str, Any]:
        """The ``session_meta`` line."""
        return self.add("session_meta", at, **dict({
            "id": self.thread, "originator": "codex-tui", "source": "cli", "thread_source": "user",
            "cwd": CWD, "cli_version": "9.9.2",
            "git": {"branch": "feature-y", "commit_hash": "0" * 40,
                    "repository_url": "https://git.example/alex/proj"}}, **payload))

    def usage(self, at: float, response: str, turn: str, inp: int, out: int, cached: int = 0, written: int = 0,
              think: int = 0, **payload: Any) -> Dict[str, Any]:
        """A ``token_usage_record`` line."""
        return self.add("token_usage_record", at, **dict({
            "response_id": response, "thread_id": self.thread, "turn_id": turn,
            "usage": {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": written,
                      "output_tokens": out, "reasoning_output_tokens": think, "total_tokens": inp + out}}, **payload))

    def item(self, at: float, turn: str, **item: Any) -> Dict[str, Any]:
        """An ``item_completed`` event."""
        return self.event("item_completed", at, thread_id=self.thread, turn_id=turn, item=item)

    def spawn(self, at: float, call_id: str, **given: Any) -> Dict[str, Any]:
        """A ``spawn_agent`` function call."""
        return self.add("response_item", at, type="function_call", name="spawn_agent", call_id=call_id,
                        arguments=json.dumps(given))


def _codex_main() -> List[Any]:
    c = Codex(CODEX_MAIN)
    c.meta(2000)
    c.event("task_started", 2001, turn_id="turn-0001", root_turn_id="turn-0001", started_at=int(BASE) + 2001)
    c.add("turn_context", 2001, turn_id="turn-0001", model="gpt-6.2-sol", effort="medium", cwd=CWD)
    c.item(2002, "turn-0001", type="UserMessage", id="item-u1", content=[{"type": "text", "text": "Add a flag"}])
    c.usage(2005, "resp_0001", "turn-0001", 1000, 200, cached=600, think=50, model="gpt-6.2-sol")
    c.spawn(2006, "call_spawn1", task_name="write_tests", message="Write tests", reasoning_effort="low",
            agent_type="worker", model="gpt-6-luna")
    c.item(2008, "turn-0001", type="CommandExecution", id="item-c1", status="failed", exit_code=2)
    c.item(2009, "turn-0001", type="CommandExecution", id="item-c2", status="completed", exit_code=0)
    c.item(2009, "turn-0001", type="SubAgentActivity", id="call_spawn1", kind="started", agent_thread_id=CODEX_CHILD,
           agent_path="/root/write_tests")
    c.item(2009, "turn-0001", type="CommandExecution", id="item-c3", status="declined", exit_code=None)
    c.usage(2010, "resp_0002", "turn-0001", 1500, 100, cached=1000)
    c.event("task_complete", 2011, turn_id="turn-0001", duration_ms=10000, error=None)
    c.event("task_started", 2100, turn_id="turn-0002", root_turn_id="turn-0002")
    c.add("response_item", 2100, type="configuration_update", reasoning={"effort": "xhigh"})
    c.item(2101, "turn-0002", type="UserMessage", id="item-u2", content=[{"type": "text", "text": "Now rename it"}])
    c.usage(2105, "resp_0003", "turn-0002", 2000, 50, cached=1500)
    c.add("compacted", 2106, message="", replacement_history=[])
    c.event("turn_aborted", 2107, turn_id="turn-0002", reason="interrupted", duration_ms=7000)
    # A turn that a schedule started: no user message.
    c.event("task_started", 2200, turn_id="turn-0004", root_turn_id="turn-0004")
    c.item(2201, "turn-0004", type="AgentMessage", id="item-a1", content=[])
    return c.lines


def _codex_child(parent: List[Any]) -> List[Any]:
    """An agent thread whose file begins with the parent's history."""
    c = Codex(CODEX_CHILD)
    history = [line for line in parent[:7] if line["type"] != "token_usage_record"]
    c.meta(2006, thread_source="subagent", parent_thread_id=CODEX_MAIN, agent_role="worker",
           agent_path="/root/write_tests", forked_from_id=CODEX_MAIN,
           subagent_history_start_ordinal=len(history) + 1,
           source={"subagent": {"thread_spawn": {"parent_thread_id": CODEX_MAIN, "depth": 1}}})
    for line in history:
        c.lines.append(dict(line, ordinal=len(c.lines), timestamp=iso(BASE + 2006)))
    c.event("task_started", 2007, turn_id="turn-0003", root_turn_id="turn-0001")
    c.add("turn_context", 2007, turn_id="turn-0003", model="gpt-6-luna", effort="low")
    c.usage(2008, "resp_0004", "turn-0003", 300, 40)
    c.event("task_complete", 2009, turn_id="turn-0003", duration_ms=2000)
    return c.lines


def _codex_old() -> List[Any]:
    """A rollout of an older version: no usage records and no ordinals."""
    def count(at: float, inp: int, cached: int, out: int, total: int) -> None:
        c.event("token_count", at, info={
            "last_token_usage": {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
                                 "reasoning_output_tokens": 0, "total_tokens": inp + out},
            "total_token_usage": {"total_tokens": total}})

    c = Codex(CODEX_OLD)
    c.meta(-5000, originator="codex_exec", source="exec")
    c.add("turn_context", -4999, turn_id="turn-0009", model="gpt-6.1-sol", effort="high")
    c.event("token_count", -4998, info=None)
    count(-4995, 500, 100, 60, 560)
    count(-4994, 500, 100, 60, 560)
    count(-4990, 700, 500, 20, 1280)
    for line in c.lines:
        del line["ordinal"]
    return c.lines


class Antigravity:
    """Builds the lines of one Antigravity conversation log."""

    def __init__(self) -> None:
        self.lines: List[Any] = []

    def add(self, step: int, at: float, kind: str, source: str, status: str = "DONE", **fields: Any) -> Dict[str, Any]:
        """Append one step and return it."""
        line = dict({"step_index": step, "source": source, "type": kind, "status": status,
                     "created_at": iso(BASE + at)[:19] + "Z"}, **fields)
        self.lines.append(line)
        return line

    def user(self, step: int, at: float, text: str) -> Dict[str, Any]:
        """A step with the user's own input."""
        return self.add(step, at, "USER_INPUT", "USER_EXPLICIT", content=(
            "<USER_REQUEST>\n%s\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>" % text))

    def model(self, step: int, at: float, inp: int, cached: int, out: int, model: str = "gemini-4-neon-high",
              **fields: Any) -> Dict[str, Any]:
        """A model step."""
        return self.add(step, at, "PLANNER_RESPONSE", "MODEL", model=model, input_tokens=inp,
                        cache_read_tokens=cached, output_tokens=out, **fields)

    def created(self, step: int, at: float, child: str) -> Dict[str, Any]:
        """The step that names the conversation of a new agent."""
        return self.add(step, at, "GENERIC", "MODEL", content="Step output\nCreated the following subagent:\n" + (
            json.dumps({"conversationId": child, "logAbsoluteUri": "file:///home/alex/log", "workspaceUris": []},
                       indent=2)))

    def message(self, step: int, at: float, sender: str, text: str = "invented-task-text") -> Dict[str, Any]:
        """A message from another conversation: the first step of an agent."""
        return self.add(step, at, "SYSTEM_MESSAGE", "SYSTEM", content=(
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n"
            "[Message] timestamp=%s sender=%s priority=normal content=%s" % (iso(BASE + at), sender, text)))


def invoke_agent(**given: Any) -> Dict[str, Any]:
    """A tool call that starts an Antigravity agent."""
    return {"name": "invoke_subagent", "args": given}


def _conversation() -> List[Any]:
    a = Antigravity()
    a.user(0, 4000, "Draw a   chart")
    a.model(1, 4002, 900, 0, 5)
    a.model(1, 4003, 900, 0, 60, thinking="invented", tool_calls=[{"name": "run_command", "args": {}},
                                                                  {"name": "view_file", "args": {}}])
    a.add(2, 4004, "GENERIC", "MODEL", "DONE", content="text", exit_code=0)
    a.add(3, 4005, "GENERIC", "MODEL", "ERROR", content="", error="invented error")
    a.add(4, 4006, "SYSTEM_MESSAGE", "SYSTEM", content="text")
    a.add(5, 4007, "NEW_KIND", "MODEL", content="text")
    a.model(6, 4008, 100, 950, 40, model="claude-opus-5-5-medium", content="Done")
    a.user(7, 4100, "Make it blue")
    a.model(8, 4102, 120, 1100, 30, model="gemini-4-neon")
    return a.lines


def _agents_conversation() -> List[Any]:
    """A conversation that starts two agents with one step."""
    a = Antigravity()
    a.user(0, 5000, "Compare the two parsers")
    a.model(1, 5002, 500, 0, 70, tool_calls=[
        invoke_agent(TypeName="research", Role="Old  parser reader", Prompt="invented-task-text", Model="flash"),
        {"name": "view_file", "args": {}},
        invoke_agent(TypeName="research", Role="New parser reader", Prompt="invented-task-text")])
    a.created(2, 5003, AGENT_CONVERSATION)
    a.add(3, 5003, "GENERIC", "MODEL", content="text")
    a.created(4, 5004, AGENT_WITHOUT_LOG)
    a.message(5, 5030, AGENT_CONVERSATION)
    a.model(6, 5032, 80, 600, 20)
    return a.lines


def _agent_conversation() -> List[Any]:
    a = Antigravity()
    a.message(0, 5003, AGENTS_CONVERSATION)
    a.model(1, 5005, 300, 0, 25, model="gemini-4-neon-low", tool_calls=[{"name": "view_file", "args": {}}])
    a.add(2, 5006, "GENERIC", "MODEL", content="text")
    a.model(3, 5020, 40, 310, 35, model="gemini-4-neon-low")
    return a.lines


def _conversation_log(root: str, conversation: str) -> str:
    return os.path.join(root, ".gemini", "antigravity", "brain", conversation, ".system_generated", "logs",
                        "transcript_full.jsonl")


def _write_conversation(root: str, mtime: float) -> str:
    """Write one conversation with its three kinds of log files. Return the path of the complete one."""
    logs = os.path.join(root, ".gemini", "antigravity", "brain", CONVERSATION, ".system_generated", "logs")
    steps = _conversation()
    full = write_lines(os.path.join(logs, "transcript_full.jsonl"), steps, mtime)
    write_lines(os.path.join(logs, "transcript.jsonl"), [
        dict(step, output_tokens=1) if step["step_index"] == 6 else step for step in steps], mtime)
    with open(full, "rb") as handle:
        raw = handle.read()
    # The tool cuts the chunks at a byte position, not at the end of a line.
    middle = len(raw) // 2
    while raw[middle - 1:middle + 1].count(b"\n"):
        middle += 1
    for number, part in enumerate((raw[:middle], raw[middle:])):
        write_text(os.path.join(logs, "chunks", "transcript_full", "%d.jsonl" % number), part.decode("utf-8"), mtime)
    with open(full, "ab") as handle:
        handle.write(b'{"step_index":9,"source":"MODEL","type":"PLANNER_RESP')
    os.utime(full, (mtime, mtime))
    write_text(os.path.join(logs, "steps.db"), SECRETS[3], mtime)
    write_text(os.path.join(root, ".gemini", "antigravity", "conversations", CONVERSATION + ".pb"), SECRETS[3], mtime)
    write_json(os.path.join(root, ".gemini", "oauth_creds.json"), {"access_token": SECRETS[3]}, mtime)
    return full


def _write_definitions(root: str, mtime: float) -> List[Dict[str, Any]]:
    """Write the settings of both tools. Return the definition records that they must give."""
    claude, codex = os.path.join(root, ".claude"), os.path.join(root, ".codex")
    files = {
        "explorer": write_text(os.path.join(claude, "agents", "explorer.md"), (
            "---\nname: explorer\ndescription: |\n  Looks for code.\n  model: wrong\nmodel: sonnet\neffort: \"low\"\n"
            "apiKey: %s\n---\nmodel: wrong\n%s\n" % (SECRETS[0], SECRETS[1])), mtime),
        "helper": write_text(os.path.join(claude, "agents", "helper-file.md"),
                             "---\nname: helper\nmodel: inherit\n---\nHelp.\n", mtime),
        "claude": write_json(os.path.join(claude, "settings.json"), {
            "model": "opus[1m]", "effortLevel": "high", "env": {"INVENTED_API_KEY": SECRETS[0]},
            "apiKeyHelper": SECRETS[1], "permissions": {"allow": [SECRETS[2]]}}, mtime),
        "worker": write_text(os.path.join(codex, "agents", "worker.toml"), (
            "# How the worker runs\nname = \"worker\"\ndeveloper_instructions = \"\"\"\nWork.\nmodel = \"wrong\"\n"
            "[not a table]\n%s\n\"\"\"\nmodel = 'gpt-6-luna'  # small\nmodel_reasoning_effort = \"low\"\n"
            "[env]\nTOKEN = \"%s\"\n" % (SECRETS[0], SECRETS[1])), mtime),
        "codex": write_text(os.path.join(codex, "config.toml"), (
            "model = \"gpt-6.2-sol\"\nnotify = [\n  \"%s\",\n]\nmodel_reasoning_effort = \"medium\"\n"
            "[profiles.x]\nmodel = \"wrong\"\nexperimental_bearer_token = \"%s\"\n" % (SECRETS[0], SECRETS[2])), mtime),
    }
    write_text(os.path.join(claude, "agents", "explorer.md.bak"), "---\nname: old\nmodel: wrong\n---\n", mtime)
    write_text(os.path.join(claude, "agents", "._explorer.md"), "not an agent", mtime)
    write_text(os.path.join(claude, "agents", "below", "deep.md"), "---\nname: deep\nmodel: wrong\n---\n", mtime)
    return [
        {"k": "definition", "tool": tool, "id": scope + ":" + name, "scope": scope, "name": name, "model": model,
         "effort": effort, "path": files[key], "mtime": mtime}
        for key, tool, scope, name, model, effort in (
            ("explorer", "claude", "agent", "explorer", "sonnet", "low"),
            ("helper", "claude", "agent", "helper", "inherit", None),
            ("claude", "claude", "default", "main", "opus[1m]", "high"),
            ("worker", "codex", "agent", "worker", "gpt-6-luna", "low"),
            ("codex", "codex", "default", "main", "gpt-6.2-sol", "medium"))]


def compress(path: str, program: str) -> str:
    """Write a zstd copy of a file and return its path."""
    target = path + ".zst"
    subprocess.run([program, "-q", "-f", path, "-o", target], check=True, stdin=subprocess.DEVNULL)
    return target


def build_home(root: str) -> Dict[str, Any]:
    """Write the invented home folder under ``root`` and return the facts about it.

    All files have the modification time ``mtime`` except the old Codex file, which has ``old_mtime``.
    """
    root = str(root)
    project = os.path.join(root, ".claude", "projects", PROJECT)
    mirror = os.path.join(root, ".claude", "projects", MIRROR)
    session_dir = os.path.join(project, SESSION_1)
    run_agents = os.path.join(session_dir, "subagents", "workflows", RUN)
    day = os.path.join(root, ".codex", "sessions", "2026", "01", "05")
    archive = os.path.join(root, ".codex", "archived_sessions")
    mtime, old_mtime = BASE + 3600, BASE - 4000

    first = _session_1()
    agent = _agent_lines(AGENT, "msg_agent1", 8)
    codex_main = _codex_main()
    run = {"runId": RUN, "workflowName": "review-all", "status": "completed", "agentCount": 1, "durationMs": 4000,
           "startTime": int((BASE + 206) * 1000), "totalTokens": 3045, "workflowProgress": []}
    paths = {
        "session_1": write_lines(os.path.join(project, SESSION_1 + ".jsonl"), first),
        "session_2": write_lines(os.path.join(project, SESSION_2 + ".jsonl"), _session_2(first)),
        "agent": write_lines(os.path.join(session_dir, "subagents", "agent-%s.jsonl" % AGENT), agent),
        "workflow_agent": write_lines(os.path.join(run_agents, "agent-%s.jsonl" % WORKFLOW_AGENT),
                                      _agent_lines(WORKFLOW_AGENT, "msg_agent2", 207)),
        "run": write_json(os.path.join(session_dir, "workflows", RUN + ".json"), run),
        "mirror_session": os.path.join(mirror, SESSION_1 + ".jsonl"),
        "mirror_agent": write_lines(os.path.join(mirror, "agent-%s.jsonl" % AGENT), agent),
        "mirror_run": write_json(os.path.join(mirror, SESSION_1, "workflows", RUN + ".json"), run),
        "codex_main": write_lines(
            os.path.join(day, "rollout-2026-01-05T10-33-20-%s.jsonl" % CODEX_MAIN), codex_main),
        "codex_child": write_lines(
            os.path.join(day, "rollout-2026-01-05T10-33-26-%s.jsonl" % CODEX_CHILD), _codex_child(codex_main)),
        "codex_old": write_lines(
            os.path.join(archive, "rollout-2026-01-05T08-36-40-%s.jsonl" % CODEX_OLD), _codex_old(), old_mtime),
        "antigravity": _write_conversation(root, mtime),
        "antigravity_parent": write_lines(_conversation_log(root, AGENTS_CONVERSATION), _agents_conversation(), mtime),
        "antigravity_agent": write_lines(_conversation_log(root, AGENT_CONVERSATION), _agent_conversation(), mtime),
    }
    shutil.copy2(paths["session_1"], paths["mirror_session"])
    write_json(paths["agent"].replace(".jsonl", ".meta.json"), {
        "agentType": "explorer", "description": "Look for callers", "model": "sonnet", "spawnDepth": 1,
        "toolUseId": "toolu_agent1"})
    write_json(paths["workflow_agent"].replace(".jsonl", ".meta.json"), {
        "agentType": "workflow-subagent", "description": "review one", "workflowPhase": "Review", "spawnDepth": 1})
    write_json(paths["mirror_agent"].replace(".jsonl", ".meta.json"), {"toolUseId": "toolu_agent1"})
    write_lines(os.path.join(run_agents, "journal.jsonl"), [{"type": "assistant", "message": {"id": "msg_journal"}}])

    return {
        "root": root, "base": BASE, "mtime": mtime, "old_mtime": old_mtime, "paths": paths, "mirror": MIRROR,
        "session_1": SESSION_1, "session_2": SESSION_2, "agent": AGENT, "workflow_agent": WORKFLOW_AGENT, "run": RUN,
        "codex_main": CODEX_MAIN, "codex_child": CODEX_CHILD, "codex_old": CODEX_OLD,
        "claude_calls": ["msg_0001", "msg_0002", "msg_0003", "msg_0004", "msg_0005", "msg_0006", "msg_agent1",
                         "msg_agent2"],
        "codex_calls": ["resp_0001", "resp_0002", "resp_0003", "resp_0004"],
        "codex_old_calls": 2,
        "human_prompts": {"claude": ["prompt-0001", "prompt-0002", "prompt-0004"],
                          "codex": ["turn-0001", "turn-0002"]},
        "files": len(paths),
        "definitions": _write_definitions(root, mtime), "secrets": list(SECRETS), "conversation": CONVERSATION,
        "antigravity_calls": ["%s:%d" % (CONVERSATION, step) for step in (1, 6, 8)],
        "antigravity_parent": AGENTS_CONVERSATION, "antigravity_agent": AGENT_CONVERSATION,
        "antigravity_agent_without_log": AGENT_WITHOUT_LOG,
        "antigravity_parent_calls": ["%s:%d" % (AGENTS_CONVERSATION, step) for step in (1, 6)],
        "antigravity_agent_calls": ["%s:%d" % (AGENT_CONVERSATION, step) for step in (1, 3)],
        "antigravity_spawns": ["%s:1:%d" % (AGENTS_CONVERSATION, n) for n in (0, 1)],
    }
