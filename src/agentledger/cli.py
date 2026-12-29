"""The ``agentledger`` command: argument parsing, terminal tables, and the sync that runs before a report."""
from __future__ import annotations

import argparse
import atexit
import configparser
import contextlib
import csv
import datetime
import io
import json
import os
import shlex
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from . import __version__, config, plan, reports, store

Row = Mapping[str, Any]

DEFAULT_DAYS = 7
COST_NOTE = "Costs are API list prices of the tokens, not a bill."
PRICE_HINT = ("Set a price, in USD per million tokens:",
              "agentledger prices set MODEL --input N --output N --cache-read N --cache-write N")
TOOLS = ("claude", "codex", "antigravity")
LIMITED = ("turns", "sessions", "tasks", "agents")
MIN_TEXT_WIDTH = 6
GOOD_TEXT_WIDTH = 18
MAX_WORKFLOWS = 20


class CliError(Exception):
    """An expected error: one line on stderr, exit status 1."""


def text(value: Any) -> str:
    """A value as one line of printable text. Control characters from transcripts never reach the terminal."""
    if value is None or value == "":
        return "-"
    return " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())


def number(value: Optional[float]) -> str:
    return "-" if value is None else "{:,.0f}".format(value)


def money(value: Optional[float]) -> str:
    """USD: ``$12.34`` below 100, ``$1,234`` from 100."""
    if value is None:
        return "-"
    return "${:.2f}".format(value) if round(value, 2) < 100 else "${:,.0f}".format(value)


def tokens(value: Optional[float]) -> str:
    """A token count: ``950``, ``12.3k``, ``4.56M``, ``1.23B``."""
    if value is None:
        return "-"
    if round(value) < 1000:
        return "%d" % round(value)
    if round(value / 1e3, 1) < 1000:
        return "%.1fk" % (value / 1e3)
    if round(value / 1e6, 2) < 1000:
        return "%.2fM" % (value / 1e6)
    return "%.2fB" % (value / 1e9)


def percent(value: Optional[float]) -> str:
    return "-" if value is None else "%.0f%%" % (value * 100)


def duration(value: Optional[float]) -> str:
    """Seconds as ``42s``, ``3m10s`` or ``1h05m``."""
    if value is None:
        return "-"
    seconds = int(round(value))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % divmod(seconds, 60)
    return "%dh%02dm" % (seconds // 3600, seconds % 3600 // 60)


def clock(value: Optional[float]) -> str:
    """Epoch seconds as local ``MM-DD HH:MM``."""
    return "-" if value is None else time.strftime("%m-%d %H:%M", time.localtime(value))


def rate(value: Optional[float]) -> str:
    return "-" if value is None else "%g" % value


@dataclass(frozen=True)
class Col:
    """One table column. ``extra`` columns are left out when the terminal is too narrow."""

    title: str
    value: Union[str, Callable[[Row], Any]]
    show: Callable[[Any], str] = text
    extra: bool = False

    @property
    def is_text(self) -> bool:
        return self.show is text

    def cell(self, row: Row) -> str:
        return self.show(row[self.value] if isinstance(self.value, str) else self.value(row))


def _cut(value: str, width: int) -> str:
    return value if len(value) <= width else value[:width - 1] + "\u2026"


def _fit(columns: Sequence[Col], cells: Sequence[Sequence[str]], width: int) -> List[Tuple[int, int]]:
    """Choose the columns that fit and their widths, as (column index, width).

    Extra columns go before a text column gets narrower than GOOD_TEXT_WIDTH.
    """
    def least(index: int, text_width: int = MIN_TEXT_WIDTH) -> int:
        full = widths[index]
        return min(full, max(text_width, len(columns[index].title))) if columns[index].is_text else full

    widths = [max([len(column.title)] + [len(row[index]) for row in cells]) for index, column in enumerate(columns)]
    kept = list(range(len(columns)))
    while sum(least(index, GOOD_TEXT_WIDTH) + 2 for index in kept) - 2 > width:
        extras = [index for index in kept if columns[index].extra]
        if not extras:
            break
        kept.remove(extras[-1])
    over = sum(widths[index] + 2 for index in kept) - 2 - width
    while over > 0:
        cuttable = [index for index in kept if widths[index] > least(index)]
        if not cuttable:
            break
        widest = max(cuttable, key=lambda index: widths[index])
        widths[widest] -= 1
        over -= 1
    return [(index, widths[index]) for index in kept]


class Printer:
    """Writes titles, tables and notes to stdout, with one blank line between blocks."""

    def __init__(self) -> None:
        self.width = shutil.get_terminal_size(fallback=(120, 24)).columns
        self.bold = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        self.empty = True

    def block(self, lines: Iterable[str]) -> None:
        if not self.empty:
            print()
        self.empty = False
        for line in lines:
            print(line)

    def _strong(self, line: str) -> str:
        return "\x1b[1m%s\x1b[0m" % line if self.bold else line

    def table(self, title: str, columns: Sequence[Col], rows: Sequence[Row]) -> None:
        """Print a table. A table without rows is left out."""
        if not rows:
            return
        cells = [[column.cell(row) for column in columns] for row in rows]
        layout = _fit(columns, cells, self.width)

        def line(values: Sequence[str]) -> str:
            parts = [_cut(values[index], width).ljust(width) if columns[index].is_text else values[index].rjust(width)
                     for index, width in layout]
            return "  ".join(parts).rstrip()

        self.block([self._strong(title), self._strong(line([column.title for column in columns]))]
                   + [line(row) for row in cells])

    def cost_note(self, unpriced: Sequence[Row]) -> None:
        """The line under every cost table."""
        note = COST_NOTE
        if unpriced:
            calls = sum(row["calls"] for row in unpriced)
            note += " Not in the sums: %s %s without a known price (%s)." % (
                number(calls), "call" if calls == 1 else "calls", ", ".join(text(row["model"]) for row in unpriced))
        self.block([note, *PRICE_HINT] if unpriced else [note])


def _warn(line: str) -> None:
    print(line, file=sys.stderr)


def _sums(key: str) -> List[Col]:
    return [Col(key, "key"), Col("turns", "turns", number), Col("calls", "calls", number), Col("cost", "cost", money),
            Col("share", "share", percent), Col("input", "in_tok", tokens, extra=True),
            Col("read", "cr_tok", tokens, extra=True),
            Col("write", lambda row: row["cw_tok"] + row["cw1h_tok"], tokens, extra=True),
            Col("output", "out_tok", tokens, extra=True)]


def _print_overview(out: Printer, data: Row) -> None:
    names = (("today", "today"), ("yesterday", "yesterday"), ("last_7_days", "last 7 days"),
             ("last_30_days", "last 30 days"))
    out.table("Overview", [
        Col("period", "key"), Col("turns", "turns", number), Col("calls", "calls", number), Col("cost", "cost", money),
        Col("agents", "sub_share", percent), Col("cache hit", "cache_hit", percent),
        Col("output", "out_tok", tokens, extra=True),
    ], [dict(data["periods"][name], key=label) for name, label in names])
    for field in ("machine", "tool", "model"):
        out.table("Today by " + field, _sums(field), data["today"]["by_" + field])
    _print_machines(out, data["machines"])
    out.cost_note(data["unpriced"])


def _print_advice(out: Printer, data: Row) -> None:
    if not data["advice"]:
        return
    names = [row["label"] for row in data["advice"]]
    width = max(map(len, names))
    last, lines = None, []
    for row, name in zip(data["advice"], names):
        state = "" if row["state"] == last else plan.LABELS[row["state"]]
        lines.append("%-11s  %s  %s" % (state, text(name).ljust(width),
                                       text(row["text"])))
        last = row["state"]
    out.block(lines)


def _print_limits(out: Printer, data: Row) -> None:
    def used(row: Row) -> str:
        return "ended" if row["ended"] else percent(row["used"])

    out.table("Plan limits", [
        Col("tool", "tool"), Col("limit", "name"), Col("used", used, str), Col("time passed", "elapsed", percent),
        Col("at reset", "at_reset", percent), Col("full at", "full_at", clock, extra=True),
        Col("resets", "resets_at", clock), Col("read", "read_at", clock), Col("API value", "cost", money, extra=True),
    ], data["limits"])


def _print_users(out: Printer, limit: Row) -> None:
    users = limit["users"]
    rows = ([dict(row, kind="session", what=row["title"] or row["id"]) for row in users["sessions"]]
            + [dict(row, kind="task", what=" ".join(filter(None, (row["folder"] or "no folder", row["branch"]))))
               for row in users["tasks"]]
            + [dict(row, kind="agent type", what=row["agent_type"] or "unknown", machine="")
               for row in users["agents"]])
    out.table("What used %s, %s" % (text(limit["tool"]), text(limit["name"])), [
        Col("kind", "kind"), Col("what", "what"), Col("machine", "machine", extra=True), Col("cost", "cost", money),
        Col("share", "share", percent)], rows)


def _print_plan(out: Printer, data: Row) -> None:
    _print_advice(out, data)
    _print_limits(out, data)
    out.table("Past windows", [
        Col("tool", "tool"), Col("limit", "name"), Col("from", "start", clock), Col("to", "end", clock),
        Col("used", lambda row: ("at least " if row["at_least"] else "") + percent(row["used"]), str),
        Col("reset", lambda row: "early" if row["early"] else "on time", str, extra=True),
        Col("last reading", "read_at", clock, extra=True), Col("API value", "cost", money, extra=True),
    ], data["past"])
    if data["reached"]:
        out.block(["%s, %s: reached 100%% in %d of the last %d window%s%s" % (
            text(row["tool"]), text(row["name"]), row["full"], row["windows"], "" if row["windows"] == 1 else "s",
            "; not known for %d" % row["unsure"] if row["unsure"] else "") for row in data["reached"]])
    for limit in data["limits"]:
        _print_users(out, limit)
    failed = [row for row in data["refreshes"] if row["error"]]
    if failed:
        out.block(["No new reading of %s: %s" % (row["tool"], text(row["error"])) for row in failed])
    if data["limits"]:
        out.block(["At reset: the use at the end of the window if the pace up to the reading stays the same.",
                   "API value: the list price of the calls in the store. Use in other apps of the same account",
                   "counts for the plan and is not in it. What used it: shares of the API value. The plan can weigh",
                   "tokens in another way."])
    else:
        out.block(["No plan readings. Codex writes them itself; for the others set claude_plan_minutes and",
                   "antigravity_plan_minutes in the config."])


def _print_machines(out: Printer, machines: Sequence[Row]) -> None:
    out.table("Machines", [Col("machine", "name"), Col("kind", "kind"), Col("last sync", "last_ok_at", clock),
                           Col("age", "age_s", duration), Col("status", "last_status")], machines)


def _print_summary(out: Printer, data: Row) -> None:
    out.table("Total", _sums("range"), [dict(data["totals"], key="all", share=None)] if data["totals"]["calls"] else [])
    for field in ("day", "machine", "tool", "model", "role", "effort"):
        out.table("By " + field, _sums(field), data["by_" + field])


def _print_models(out: Printer, data: Row) -> None:
    out.table("Calls by model, effort and role", [
        Col("model", "model"), Col("effort", "effort"), Col("role", "role"), Col("calls", "calls", number),
        Col("cost", "cost", money), Col("share", "share", percent), Col("ctx/call", "ctx_avg", tokens),
        Col("out/call", "out_avg", tokens), Col("cache hit", "cache_hit", percent),
        Col("think", "think_share", percent, extra=True), Col("threads", "threads", number, extra=True),
        Col("other req", "req_other", number, extra=True),
    ], data["rows"])
    out.table("Turns by lead model (descriptive: harder work often goes to larger models)", [
        Col("model", "model"), Col("effort", "effort"), Col("turns", "turns", number), Col("cost", "cost", money),
        Col("median", "cost_median", money), Col("p90", "cost_p90", money),
        Col("unpriced", "unpriced_turns", number), Col("agents", "sub_share", percent),
        Col("time", "duration_median_s", duration), Col("stopped", "interrupted_pct", percent, extra=True),
        Col("tool err", "tool_error_pct", percent, extra=True),
        Col("corrected?", "maybe_corrected_pct", percent, extra=True),
        Col("api err", "api_error_pct", percent, extra=True), Col("denied", "denial_pct", percent, extra=True),
        Col("PRs", "pr_turns", number, extra=True), Col("compacted", "compaction_turns", number, extra=True),
    ], data["leads"])


def _outcome(turn: Row) -> str:
    marks = ["stopped"] if turn["interrupted"] else []
    for name, label in (("tool_errors", "tool err"), ("api_errors", "api err"), ("denials", "denied"),
                        ("compactions", "compacted")):
        if turn[name]:
            marks.append("%s %d" % (label, turn[name]))
    if turn["pr"]:
        marks.append("PR")
    if turn["maybe_corrected"]:
        marks.append("maybe corrected")
    return ", ".join(marks)


def _turn_columns() -> List[Col]:
    return [Col("time", "ts", clock), Col("prompt", lambda turn: turn["text"] or turn["command"]),
            Col("cost", "cost", money), Col("agents", "sub_cost", money), Col("calls", "calls", number),
            Col("took", "duration_s", duration), Col("model", "lead_model"), Col("effort", "lead_effort", extra=True),
            Col("outcome", _outcome, extra=True), Col("project", "project", extra=True),
            Col("session", lambda turn: (turn["session"] or "")[:8], extra=True)]


def _print_turns(out: Printer, data: Row) -> None:
    stats = data["stats"]
    out.table("Turns, most expensive first", _turn_columns(), data["rows"])
    out.table("All turns", [Col("", "key"), Col("turns", "turns", number), Col("calls", "calls", number),
                            Col("cost", "cost", money), Col("median", "cost_median", money),
                            Col("p90", "cost_p90", money), Col("unpriced", "unpriced_turns", number)],
              [dict(stats, key="turns", calls=None),
               {"key": "no prompt", "turns": None, "calls": stats["no_prompt_calls"], "cost": stats["no_prompt_cost"],
                "cost_median": None, "cost_p90": None, "unpriced_turns": None}]
              if stats["turns"] or stats["no_prompt_calls"] else [])


def _print_sessions(out: Printer, data: Row) -> None:
    out.table("Sessions by cost (%d of %d)" % (len(data["rows"]), data["total"]), [
        Col("last call", "last_ts", clock), Col("title", "title"), Col("session", lambda row: (row["id"] or "")[:8]),
        Col("turns", "turns", number), Col("calls", "calls", number), Col("cost", "cost", money),
        Col("agents", "sub_cost", money), Col("cache hit", "cache_hit", percent, extra=True),
        Col("max ctx", "ctx_max", tokens, extra=True), Col("project", "project", extra=True),
        Col("machine", "machine", extra=True),
        Col("models", lambda row: ", ".join(map(text, row["models"])), extra=True),
    ], data["rows"])


def _print_tasks(out: Printer, data: Row) -> None:
    def outcome(task: Row) -> str:
        return ", ".join("%s %d" % (label, task[name]) for name, label in (
            ("interrupted", "stopped"), ("tool_errors", "tool err"), ("api_errors", "api err"),
            ("compactions", "compacted")) if task[name])

    def link(pull: Row) -> str:
        return "#%d" % pull["number"] if pull["number"] is not None else text(pull["url"])

    out.table("Tasks by cost (%d of %d): sessions with the same machine, folder and branch" % (
        len(data["rows"]), data["tasks"]), [
        Col("last call", "last_ts", clock), Col("folder", "folder"), Col("branch", "branch"),
        Col("sessions", "sessions", number), Col("turns", "turns", number), Col("cost", "cost", money),
        Col("agents", "sub_cost", money), Col("days", "days", number, extra=True),
        Col("PRs", lambda task: ", ".join(map(link, task["prs"])), extra=True),
        Col("machine", "machine", extra=True), Col("calls", "calls", number, extra=True),
        Col("outcome", outcome, extra=True),
        Col("models", lambda task: ", ".join(text(row["model"]) for row in task["models"]), extra=True),
    ], data["rows"])
    if data["rows"]:
        total = data["total"]
        out.block(["All tasks: %s sessions, %s turns, %s calls, %s" % (
            number(total["sessions"]), number(total["turns"]), number(total["calls"]), money(total["cost"]))])


def _defined(row: Row) -> str:
    """Model and effort as one cell. ``row`` is a definition or None."""
    return "%s / %s" % (text(row["model"]), text(row["effort"])) if row else "-"


def _verdicts(counts: Mapping[str, int]) -> str:
    """Run counts per verdict, the mismatches first and in capitals."""
    return ", ".join("%d %s" % (counts[name], label) for name, label in (
        ("mismatch", "MISMATCH"), ("override", "override"), ("match", "match")) if counts[name])


def _mismatch_lines(agents: Iterable[Row]) -> Iterable[str]:
    for row in agents:
        wrong = [(name, row[name]["mismatch"]) for name in ("model", "effort") if row[name]["mismatch"]]
        if wrong:
            yield "MISMATCH: %s on %s (%s): %s of %s runs%s" % (
                text(row["agent_type"]), text(row["machine"]), text(row["tool"]),
                " and ".join("%s in %s" % (name, number(count)) for name, count in wrong), number(row["runs"]),
                ", %s" % money(row["mismatch_cost"]) if row["model"]["mismatch"] else "")


def _print_routing(out: Printer, data: Row) -> None:
    lines = [_cut(line, out.width) for line in _mismatch_lines(data["agents"])]
    if lines:
        out.block(lines)
    out.table("Agent types: defined against actual model / effort", [
        Col("type", "agent_type"), Col("defined", lambda row: _defined(row["defined"])),
        Col("used most", lambda row: _defined(row["actual"][0])), Col("runs", "runs", number),
        Col("cost", "cost", money), Col("model", lambda row: _verdicts(row["model"])),
        Col("effort", lambda row: _verdicts(row["effort"]), extra=True), Col("mixed", "mixed", number, extra=True),
        Col("machine", "machine", extra=True),
        Col("tool", "tool", extra=True),
        Col("asked", lambda row: ", ".join("%d x %s" % (item["runs"], _defined(item)) for item in row["requested"]
                                           if item["model"] or item["effort"]), extra=True),
    ], data["agents"])
    costs = [Col("cost", "cost", money), Col("on default", "default_cost", money), Col("on other", "other_cost", money),
             Col("no default", "none_cost", money)]
    out.table("Main sessions: spend on the default model and on others", [
        Col("machine", "machine"), Col("tool", "tool"), Col("default", lambda row: _defined(row["defined"])),
    ] + costs + [Col("other", "other_share", percent), Col("calls", "calls", number, extra=True)], data["main"])
    days = [dict(day, machine=row["machine"], tool=row["tool"]) for row in data["main"] for day in row["by_day"]]
    out.table("Main sessions by day", [
        Col("day", "day", str), Col("machine", "machine"), Col("tool", "tool"),
    ] + costs + [Col("models", lambda day: ", ".join(
        "%s %s" % (text(name), money(cost))
        for name, cost in sorted(day["models"].items(), key=lambda item: -item[1])), extra=True)],
        sorted(days, key=lambda day: day["day"]))
    out.table("Definitions in force", [
        Col("name", "name"), Col("scope", "scope"), Col("model", "model"), Col("effort", "effort"),
        Col("since", "since", clock), Col("machine", "machine"), Col("tool", "tool"), Col("path", "path", extra=True),
    ], sorted((row for row in data["definitions"] if row["in_force"]),
              key=lambda row: (row["machine"], row["tool"], row["scope"] or "", row["name"] or "")))
    if not data["definitions"] and not out.empty:
        out.block(["No definitions are stored here, so there is nothing to compare with."])


def _print_session(out: Printer, data: Row) -> None:
    head = data["session"]
    out.block([_cut("%s: %s" % (name, value), out.width) for name, value in (
        ("Session", text(head["id"])), ("Title", text(head["title"])), ("Project", text(head["project"])),
        ("Where", "%s on %s" % (text(head["tool"]), text(head["machine"]))),
        ("Time", "%s to %s" % (clock(head["first_ts"]), clock(head["last_ts"]))),
        ("Cost", "%s (agents %s) in %s calls and %s turns" % (
            money(head["cost"]), money(head["sub_cost"]), number(head["calls"]), number(head["turns"]))),
    )])
    out.table("Turns", [column for column in _turn_columns() if column.title not in ("project", "session")],
              data["turns"])
    if data["no_prompt"]["calls"]:
        out.block(["No prompt: %s calls, %s" % (number(data["no_prompt"]["calls"]), money(data["no_prompt"]["cost"]))])
    out.table("Agent runs", _run_columns(), data["agents"])


def _run_columns() -> List[Col]:
    return [Col("start", "start_ts", clock), Col("type", "agent_type"), Col("label", "label"), Col("model", "model"),
            Col("effort", "effort", extra=True), Col("cost", "cost", money), Col("calls", "calls", number),
            Col("first ctx", "first_ctx", tokens), Col("took", "duration_s", duration),
            Col("status", "status", extra=True),
            Col("also ran", lambda run: ", ".join(sorted({text(part["model"]) for part in run["models"]}
                                                         - {text(run["model"])})), extra=True)]


def _print_agents(out: Printer, data: Row) -> None:
    out.table("Agent types", [
        Col("type", "agent_type"), Col("model", "model"), Col("effort", "effort"), Col("runs", "runs", number),
        Col("cost", "cost", money), Col("per run", "cost_avg", money), Col("first ctx", "first_ctx_avg", tokens),
        Col("took", "duration_avg_s", duration), Col("calls/run", "calls_avg", number, extra=True),
        Col("ctx p90", "first_ctx_p90", tokens, extra=True), Col("backgr.", "background", number, extra=True),
        Col("failed", "failed", number, extra=True), Col("mixed", "mixed", number, extra=True),
    ], data["types"])
    out.table("Asked for another model or effort", [
        Col("type", "agent_type"), Col("asked", "req_model"), Col("got", "model"), Col("asked effort", "req_effort"),
        Col("got effort", "effort"), Col("runs", "runs", number), Col("cost", "cost", money),
    ], data["mismatch"])
    out.table("Agent runs by cost (%d of %d)" % (len(data["runs"]), data["total"]), _run_columns(), data["runs"])
    workflows = data["workflows"][:MAX_WORKFLOWS]
    out.table("Workflows by cost (%d of %d)" % (len(workflows), len(data["workflows"])), [
        Col("start", "start_ts", clock), Col("workflow", "name"), Col("status", "status"),
        Col("agents", "agents", number), Col("cost", "cost", money), Col("took", "duration_s", duration),
        Col("run", "id", extra=True),
    ], workflows)


def _print_features(out: Printer, data: Row) -> None:
    flags = []
    for row in data["flags"]:
        flags += [row, dict(row["without"], key="without " + row["key"])]
    out.table("Prompt flags", [
        Col("flag", "key"), Col("turns", "turns", number), Col("cost", "cost", money), Col("share", "share", percent),
        Col("per turn", "cost_per_turn", money), Col("unpriced", "unpriced_turns", number),
    ], flags if any(row["turns"] for row in data["flags"]) else [])
    workflows = data["workflows"]
    out.table("Workflows", [Col("runs", "runs", number), Col("agents", "agents", number), Col("cost", "cost", money)],
              [workflows] if workflows["runs"] else [])
    out.table("Skills", [Col("skill", "key"), Col("uses", "uses", number), Col("calls", "calls", number),
                         Col("cost", "cost", money)], data["skills"])
    out.table("Slash commands", [Col("command", "key"), Col("turns", "turns", number), Col("cost", "cost", money)],
              data["commands"])
    out.table("Effort", [Col("tool", "tool"), Col("effort", "effort"), Col("calls", "calls", number),
                         Col("cost", "cost", money), Col("share", "share", percent)], data["effort"])
    out.table("Fast mode", [Col("calls", "calls", number), Col("cost", "cost", money)],
              [data["fast"]] if data["fast"]["calls"] else [])
    out.table("Compactions", [Col("trigger", "trigger"), Col("count", "count", number),
                              Col("tokens before", "n_avg", tokens)], data["compactions"])
    out.table("Agent and workflow starts", [Col("tool", "tool"), Col("kind", "kind"), Col("count", "count", number),
                                            Col("background", "background", number)], data["spawns"])
    out.table("Entry points", [Col("tool", "tool"), Col("entry", "entry"), Col("sessions", "sessions", number),
                               Col("calls", "calls", number), Col("cost", "cost", money)], data["entries"])


def _print_efficiency(out: Printer, data: Row) -> None:
    cache = data["cache"]
    groups = [dict(row, group=field) for field in ("tool", "machine", "role") for row in cache["by_" + field]]
    out.table("Cache hit rate", [Col("by", "group"), Col("", "key"), Col("cache hit", "cache_hit", percent),
                                 Col("context", "ctx_tok", tokens), Col("cost", "cost", money)], groups)
    classes = data["cost_by_class"]
    out.table("Cost by token class", [
        Col("tool", "key"), Col("uncached in", "input", money), Col("cache read", "cache_read", money),
        Col("cache write", "cache_write", money), Col("output", "output", money), Col("total", "total", money),
    ], classes["by_tool"] + [dict(classes["total"], key="all")] if classes["by_tool"] else [])
    out.table("Cache rebuilds by cause", [
        Col("cause", "cause"), Col("events", "events", number), Col("tokens", "tokens", tokens),
        Col("extra cost", "extra_cost", money)], [row for row in data["rebuilds"]["causes"] if row["events"]])
    if any(row["cause"] == "compaction" and row["events"] for row in data["rebuilds"]["causes"]):
        out.block(["A rebuild after a compaction is no loss by itself: the shorter context makes later calls",
                   "cheaper."])
    out.table("Largest rebuilds", [
        Col("time", "ts", clock), Col("session", lambda row: row["title"] or row["session"]), Col("model", "model"),
        Col("cause", "cause"), Col("tokens", "tokens", tokens), Col("extra cost", "extra_cost", money),
    ], data["rebuilds"]["largest"])
    out.table("Context size per call", [
        Col("context", "key"), Col("calls", "calls", number), Col("cost", "cost", money),
        Col("share", "share", percent)], data["context"]["buckets"] if data["context"]["ctx_avg"] else [])
    out.table("Average context", [Col("tool", "tool"), Col("role", "role"), Col("ctx/call", "ctx_avg", tokens)],
              data["context"]["ctx_avg"])
    first = data["first_request"]
    out.table("First request of agent runs", [Col("runs", "runs", number), Col("median", "median", tokens),
                                              Col("p90", "p90", tokens)], [first] if first["runs"] else [])
    out.table("First request of main sessions", [
        Col("machine", "machine"), Col("tool", "tool"), Col("sessions", "sessions", number),
        Col("median", "median", tokens), Col("p90", "p90", tokens)], data["first_request_main"])
    out.table("Thinking", [
        Col("model", "model"), Col("output", "out_tok", tokens), Col("thinking", "think_tok", tokens),
        Col("share", "think_share", percent)], data["thinking"])
    out.table("Most expensive calls", [
        Col("time", "ts", clock), Col("session", lambda row: row["title"] or row["session"]), Col("model", "model"),
        Col("cost", "cost", money), Col("context", "ctx", tokens), Col("uncached", "miss", tokens),
        Col("output", "out_tok", tokens)], data["top_calls"])


def _print_format_changes(out: Printer, found: Sequence[Row]) -> None:
    lines = ["  %s, %s: %s" % (
        text(row["machine"]), text(row["tool"]),
        "%d of %d new calls have no token counts" % (row["empty"], row["calls"]) if row["calls"]
        else "%d changed transcripts and no new call" % row["files"]) for row in found]
    if lines:
        out.block(["Costs can be too low. A tool may write its transcripts in a new format:"] + lines
                  + ["Look for a newer version of agentledger."])


def _print_health(out: Printer, data: Row) -> None:
    _print_machines(out, data["machines"])
    _print_format_changes(out, data["format_changes"])
    unread = ["  %s: %s" % (text(row["name"]), text(note)) for row in data["machines"] for note in row["notes"]]
    if unread:
        out.block(["Notes of the last sync. A read of every file tries again: agentledger sync --full"] + unread)
    if data["unfinished_sync"]:
        out.block(["The last sync did not finish, so some costs and turns are missing. Run: agentledger sync"])
    out.table("Remote check", [Col("machine", "machine"), Col("reachable", lambda row: "yes" if row["ok"] else "no"),
                               Col("detail", "detail")], data["checks"])
    out.table("Transcript files", [
        Col("machine", "machine"), Col("tool", "tool"), Col("files", "files", number), Col("lines", "lines", number),
        Col("bad lines", "bad_lines", number),
        Col("skipped", lambda row: ", ".join("%s: %d" % item for item in sorted(row["skipped"].items()))),
    ], data["files"])
    out.table("Model and effort definitions", [
        Col("machine", "machine"), Col("tool", "tool"), Col("current", "count", number)], data["definitions"])
    out.table("Models without a price", [Col("model", "model"), Col("calls", "calls", number),
                                         Col("tokens", "tokens", tokens)], data["unpriced"])
    out.table("Mirror folders that match no machine", [Col("folder", "name"), Col("calls", "calls", number),
                                                       Col("cost", "cost", money)], data["mirrors"])
    check = [dict(data["cost_check"][name], key=label)
             for name, label in (("session", "whole session"), ("main", "main thread"))]
    out.table("Stored cost divided by the cost Claude Code reported", [
        Col("scope", "key"), Col("sessions", "n", number), Col("median", "median", percent),
        Col("p10", "p10", percent), Col("p90", "p90", percent), Col("no price", "unpriced", number),
    ], check if any(row["n"] or row["unpriced"] for row in check) else [])
    loose, facts = data["no_prompt"], data["store"]
    out.table("Store", [Col("table", "table"), Col("rows", "rows", number)],
              [{"table": name, "rows": count} for name, count in facts["rows"].items()])
    out.block([
        "Calls without a prompt: %s, %s (%s of all cost)" % (
            number(loose["calls"]), money(loose["cost"]), percent(loose["share"])),
        "Calls without a time, which are in no report of a range: %s, %s" % (
            number(data["no_time"]["calls"]), money(data["no_time"]["cost"])),
        "Threads known only by reference: %s" % number(data["stubs"]),
        "Schema %s, prices as of %s" % (text(facts["schema"]), text(facts["prices_as_of"])),
    ])
    out.cost_note(data["unpriced"])


def _long_context(price: Row) -> Optional[str]:
    if price["long_over"] is None:
        return None
    return "over %s: in x%s, out x%s" % (tokens(price["long_over"]), rate(price["long_in_mult"] or 1),
                                         rate(price["long_out_mult"] or 1))


def _print_prices(out: Printer, data: Row) -> None:
    out.table("USD per million tokens, by model id prefix", [
        Col("model", "pattern"), Col("in", "input", rate), Col("out", "output", rate), Col("read", "cache_read", rate),
        Col("write", "cache_write", rate), Col("write 1h", "cache_write_1h", rate), Col("fast x", "fast_mult", rate),
        Col("long context", _long_context, extra=True),
    ], data["prices"])
    out.block(sorted({"As of %s: %s" % (text(row["as_of"]), text(row["source"])) for row in data["prices"]}))


PRINTERS: Dict[str, Callable[[Printer, Row], None]] = {
    "summary": _print_summary, "models": _print_models, "turns": _print_turns, "sessions": _print_sessions,
    "agents": _print_agents, "features": _print_features, "efficiency": _print_efficiency, "tasks": _print_tasks,
    "routing": _print_routing,
}


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _load_config() -> config.Config:
    try:
        return config.load()
    except (ValueError, configparser.Error) as error:
        raise CliError("config error in %s: %s" % (config.paths().config_file, text(error)))


def _date(value: str) -> datetime.date:
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise CliError("bad date %r: use YYYY-MM-DD" % value)


def _range(args: argparse.Namespace) -> Tuple[float, float]:
    """The range the options ask for: ``--days``, or ``--since`` and an inclusive ``--until``."""
    if args.since is None:
        if args.until is not None:
            raise CliError("--until needs --since")
        return reports.period(_days(args.days, DEFAULT_DAYS))
    if args.days is not None:
        raise CliError("use --days or --since, not both")
    since = _date(args.since)
    until = _date(args.until) if args.until is not None else None
    if until is not None and until < since:
        raise CliError("--until is before --since")
    end = time.time() if until is None else reports.day_start(until + datetime.timedelta(days=1))
    return reports.day_start(since), end


def _days(value: Optional[int], default: int) -> int:
    if value is not None and not 1 <= value <= 36500:
        raise CliError("--days must be between 1 and 36500")
    return default if value is None else value


def _limit(args: argparse.Namespace) -> Dict[str, int]:
    if args.limit is None:
        return {}
    if args.limit < 1:
        raise CliError("--limit must be 1 or more")
    return {"limit": args.limit}


def _result_line(result: Any) -> str:
    return "%s: %s, %s records, %.1fs" % (result.machine, text(result.status), number(result.records), result.seconds)


def _last_try(conn: sqlite3.Connection) -> Optional[float]:
    return conn.execute("SELECT MAX(last_try_at) FROM machines").fetchone()[0]


def _progress(line: str) -> None:
    if sys.stderr.isatty():
        _warn(line)


def _run_sync(conn: sqlite3.Connection, cfg: config.Config, emit: Callable[[str], None], **options: Any) -> bool:
    """Sync and emit one line per machine. Return False when a machine failed."""
    from . import sync

    if _last_try(conn) is None:
        _warn("First sync: reading all transcripts. This can take some minutes.")
    try:
        results = sync.sync(conn, cfg, progress=_progress, **options)
    except ValueError as error:
        raise CliError(text(error))
    for result in results:
        emit(_result_line(result))
        for note in result.notes:
            emit("  " + text(note))
    return all(result.ok for result in results)


def _connect(args: argparse.Namespace, db_file: Optional[str] = None) -> sqlite3.Connection:
    """Open the store; ``main`` closes it when the command ends."""
    conn = store.connect(db_file)
    args.cleanup.callback(conn.close)
    return conn


def _open_store(args: argparse.Namespace) -> sqlite3.Connection:
    """Open the store and, unless ``--no-sync``, sync first the machines whose data is old."""
    from . import sync

    cfg = _load_config()
    conn = _connect(args)
    if store.is_demo(conn):
        return conn
    unfinished = sync.unfinished(conn)
    if args.no_sync:
        if unfinished:
            _warn("The last sync did not finish, so some costs and turns are missing. Run: agentledger sync")
        return conn
    stale = sync.stale_machines(conn, cfg, cfg.auto_sync_minutes * 60)
    if stale or unfinished:
        _run_sync(conn, cfg, _warn, only=stale or [cfg.local_name])
    return conn


def _cmd_overview(args: argparse.Namespace) -> int:
    conn = _open_store(args)
    data = reports.overview(conn, machine=args.machine, tool=args.tool)
    if args.json:
        _print_json(data)
    else:
        out = Printer()
        _print_format_changes(out, reports.format_changes(conn))
        limits = plan.plan(conn, tool=args.tool)
        _print_advice(out, limits)
        _print_limits(out, limits)
        _print_overview(out, data)
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    data = reports.plan_limits(_open_store(args), tool=args.tool)
    if args.json:
        _print_json(data)
    else:
        _print_plan(Printer(), data)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    start, end = _range(args)
    limit = _limit(args)
    options = limit if args.command in LIMITED else {}
    data = reports.REPORTS[args.command](_open_store(args), start, end, args.machine, args.tool, **options)
    if args.json:
        _print_json(data)
        return 0
    out = Printer()
    PRINTERS[args.command](out, data)
    if out.empty:
        out.block(["No usage in this range."])
    else:
        out.cost_note(data["unpriced"])
    return 0


def _cmd_session(args: argparse.Namespace) -> int:
    conn = _open_store(args)
    try:
        data = reports.session(conn, args.id)
    except LookupError as error:
        raise CliError(str(error.args[0]))
    if args.json:
        _print_json(data)
    else:
        out = Printer()
        _print_session(out, data)
        out.cost_note(data["unpriced"])
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from . import sync

    data = reports.health(_open_store(args))
    cfg = _load_config()
    data["checks"] = []
    for name in sorted(cfg.machines):
        ok, detail = sync.check_machine(cfg, name)
        data["checks"].append({"machine": name, "ok": ok, "detail": detail})
    if args.json:
        _print_json(data)
    else:
        _print_health(Printer(), data)
    return 0


def _cmd_prices(args: argparse.Namespace) -> int:
    data = reports.price_table(_connect(args))
    if not data["prices"]:
        # Before the first sync: show what a sync would load, without touching the store.
        scratch = _connect(args, ":memory:")
        _load_prices(scratch)
        data = reports.price_table(scratch)
    if args.json:
        _print_json(data)
    else:
        _print_prices(Printer(), data)
    return 0


def _load_prices(conn: sqlite3.Connection) -> None:
    from . import prices

    try:
        prices.load_prices(conn, _load_config().prices)
    except ValueError as error:
        raise CliError("config error in %s: %s" % (config.paths().config_file, error))


SYNC_RUNS = ("A sync is running. It works with the prices that it started with: the stored costs change at the "
             "next sync.")


def _reprice(args: argparse.Namespace) -> Tuple[sqlite3.Connection, bool]:
    """Load the prices of the changed config into the store and compute every cost again.

    The second value is False when a sync is running: its last step would put the costs back to the prices that
    it started with.
    """
    from . import derive, sync

    conn = _connect(args)
    with sync.lock(conn) as free:
        if free:
            # An end between the two steps would leave old costs under new prices. The mark makes the next
            # command compute them.
            sync.mark_unfinished(conn, True)
            try:
                _load_prices(conn)
            except CliError:
                sync.mark_unfinished(conn, False)  # the price table is as it was
                raise
            derive.derive(conn)
            sync.mark_unfinished(conn, False)
    return conn, free


def _cmd_prices_set(args: argparse.Namespace) -> int:
    from . import prices

    long_context = [args.long_over, args.long_in_mult, args.long_out_mult]
    if None in long_context and any(value is not None for value in long_context):
        raise CliError("--long-over, --long-in-mult and --long-out-mult go together")
    _load_config()
    given = {key: getattr(args, key) for key in config.PRICE_KEYS if getattr(args, key) is not None}
    values, assumed = prices.complete(args.prefix, given)
    try:
        config.set_price(args.prefix, values)
    except ValueError as error:
        raise CliError(str(error))
    conn, applied = _reprice(args)
    calls = conn.execute("SELECT COUNT(*) FROM calls WHERE " + prices.FITS_SQL.format(model="model", pattern=":p"),
                         {"p": args.prefix}).fetchone()[0]
    print("Price of %s: input %s, output %s (USD per million tokens). Stored calls with such a model id: %s." % (
        text(args.prefix), rate(args.input), rate(args.output), number(calls)))
    if prices.TIER_MARK not in args.prefix:
        tiered = conn.execute("SELECT model, COUNT(*) FROM calls WHERE substr(model, 1, length(:p)) = :p "
                              "AND instr(model, :mark) > 0 GROUP BY model ORDER BY model",
                              {"p": args.prefix, "mark": prices.TIER_MARK}).fetchall()
        if tiered:
            print('Not used for %s: a model id with "%s" needs its own price.' % (
                ", ".join("%s (%s %s)" % (text(model), number(count), "call" if count == 1 else "calls")
                          for model, count in tiered), prices.TIER_MARK))
    if assumed:
        print("Not given: %s." % "; ".join(assumed))
    if not applied:
        print(SYNC_RUNS)
    print("Remove it with: agentledger prices unset %s" % shlex.quote(args.prefix))
    return 0


def _cmd_prices_unset(args: argparse.Namespace) -> int:
    _load_config()
    if not config.remove_price(args.prefix):
        raise CliError("no price for %r in the config" % args.prefix)
    _, applied = _reprice(args)
    print("Removed the price of %s from the config. %s" % (
        text(args.prefix), "Costs are computed again." if applied else SYNC_RUNS))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = _load_config()
    known = [cfg.local_name] + sorted(cfg.machines)
    for name in args.machine or ():
        if name not in known:
            raise CliError("unknown machine %r: known are %s" % (name, ", ".join(known)))
    days = None if args.days is None else _days(args.days, DEFAULT_DAYS)
    return 0 if _run_sync(_connect(args), cfg, print, only=args.machine, days=days, full=args.full) else 1


def _write_private(target: Union[str, Path], content: str) -> Path:
    """Write a file that only the user can read: exports and the page hold prompt text.

    The text goes to a new file that then takes the name. So a file that was there with a wider mode does not
    keep that mode, and a link under that name is replaced, not followed.
    """
    path = Path(target).expanduser().absolute()
    descriptor, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(name, str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    return path


def _csv_cell(value: Any) -> Any:
    """A value for a CSV file. Text comes from transcripts: it must not reach a terminal with control characters
    in it, and a spreadsheet must not take it for a formula."""
    if isinstance(value, list):
        value = ",".join(map(str, value))
    if not isinstance(value, str):
        return value
    value = "".join(char if char.isprintable() else " " for char in value)
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def _csv(rows: Sequence[Row]) -> str:
    buffer = io.StringIO()
    if rows:
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_cell(value) for key, value in row.items()})
    return buffer.getvalue()


def _cmd_export(args: argparse.Namespace) -> int:
    start, end = _range(args)
    limit = _limit(args).get("limit")
    conn = _open_store(args)
    if args.what == "calls":
        rows = reports.call_rows(conn, start, end, args.machine, args.tool)["rows"][:limit]
    else:
        rows = reports.REPORTS[args.what](conn, start, end, args.machine, args.tool, limit=limit)["rows"]
    content = _csv(rows) if args.format == "csv" else json.dumps(rows, indent=2) + "\n"
    if args.out:
        _warn("%s rows written to %s" % (number(len(rows)), _write_private(args.out, content)))
    else:
        sys.stdout.write(content)
    return 0


def _cmd_machines_list(args: argparse.Namespace) -> int:
    cfg = _load_config()
    state = {row["name"]: row for row in reports.health(_connect(args))["machines"]}
    known = [(cfg.local_name, "local", None)] + [(name, "ssh", cfg.machines[name]) for name in sorted(cfg.machines)]
    Printer().table("Machines", [
        Col("machine", "name"), Col("kind", "kind"), Col("ssh target", "target"),
        Col("last sync", "last_ok_at", clock), Col("status", "last_status"),
    ], [{"name": name, "kind": kind, "target": target, "last_ok_at": state.get(name, {}).get("last_ok_at"),
         "last_status": state.get(name, {}).get("last_status") or "never synced"} for name, kind, target in known])
    return 0


def _cmd_machines_add(args: argparse.Namespace) -> int:
    from . import sync

    if args.name == _load_config().local_name:
        raise CliError("%r is the name of this machine" % args.name)
    try:
        config.add_machine(args.name, args.target)
    except ValueError as error:
        raise CliError(str(error))
    ok, detail = sync.check_machine(_load_config(), args.name)
    print("Added %s. %s: %s" % (args.name, "Reachable" if ok else "Not reachable now", text(detail)))
    return 0


def _cmd_machines_remove(args: argparse.Namespace) -> int:
    _load_config()
    if not config.remove_machine(args.name):
        raise CliError("no machine %r in the config" % args.name)
    print("Removed %s from the config. Its data stays in the store." % args.name)
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from . import server

    server.serve(port=args.port, open_browser=not args.no_open)
    return 0


def _service(action: Callable[..., Any], *arguments: Any) -> Any:
    from . import service

    try:
        return action(*arguments)
    except service.ServiceError as error:
        raise CliError(str(error))


def _cmd_service_install(args: argparse.Namespace) -> int:
    from . import service

    path = _service(service.install, args.port)
    print("Installed %s\n" % path)
    print(path.read_text(encoding="utf-8"))
    print("The dashboard: http://127.0.0.1:%d/" % args.port)
    print("Remove the service with: agentledger service remove")
    return 0


def _cmd_service_remove(args: argparse.Namespace) -> int:
    from . import service

    print("Removed the service." if _service(service.remove) else "The service was not installed.")
    return 0


def _cmd_service_status(args: argparse.Namespace) -> int:
    from . import service

    state = _service(service.status)
    running = "yes" + (", process %d" % state["pid"] if state["pid"] else "") if state["running"] else "no"
    print("Installed: %s (%s)" % ("yes" if state["installed"] else "no", state["path"]))
    print("Loaded: %s" % ("yes" if state["loaded"] else "no"))
    print("Running: %s" % running)
    return 0


def _cmd_html(args: argparse.Namespace) -> int:
    from . import server

    days = _days(args.days, DEFAULT_DAYS)
    page = server.render_page(reports.dashboard(_open_store(args), days))
    path = _write_private(args.out or config.paths().data_dir / "dashboard.html", page)
    print(path)
    if args.open:
        import webbrowser

        webbrowser.open(path.as_uri())
    return 0


def _parser() -> argparse.ArgumentParser:
    no_sync = argparse.ArgumentParser(add_help=False)
    no_sync.add_argument("--no-sync", action="store_true", help="use the stored data, do not sync first")
    as_json = argparse.ArgumentParser(add_help=False)
    as_json.add_argument("--json", action="store_true", help="print the report as JSON")
    filters = argparse.ArgumentParser(add_help=False)
    filters.add_argument("--machine", metavar="M", help="only this machine")
    filters.add_argument("--tool", choices=TOOLS, help="only this tool")
    ranged = argparse.ArgumentParser(add_help=False, parents=[filters, no_sync])
    ranged.add_argument("--days", type=int, metavar="N", help="the last N days, today included (default 7)")
    ranged.add_argument("--since", metavar="DATE", help="from this local date, YYYY-MM-DD")
    ranged.add_argument("--until", metavar="DATE", help="to this local date, included; needs --since")
    ranged.add_argument("--limit", type=int, metavar="N",
                        help="at most N rows (turns, sessions, tasks, agents, export)")

    parser = argparse.ArgumentParser(prog="agentledger", description="Usage and cost of AI coding agents.",
                                     epilog="Without a command: the overview.")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    def command(name: str, run: Callable[[argparse.Namespace], int], summary: str,
                *parents: argparse.ArgumentParser) -> argparse.ArgumentParser:
        child = commands.add_parser(name, help=summary, description=summary, parents=list(parents))
        child.set_defaults(run=run)
        return child

    command("overview", _cmd_overview, "today, yesterday, 7 and 30 days", filters, no_sync, as_json)
    command("plan", _cmd_plan, "how much of the plan limits is used", no_sync, as_json).add_argument(
        "--tool", choices=TOOLS, help="only this tool")
    sync = command("sync", _cmd_sync, "read new transcripts from all machines")
    sync.add_argument("--days", type=int, metavar="N", help="on a first sync, read only the last N days")
    sync.add_argument("--full", action="store_true", help="read everything again")
    sync.add_argument("--machine", action="append", metavar="NAME", help="only this machine; can be repeated")
    for name, summary in (("summary", "totals by day, machine, tool, model, role and effort"),
                          ("models", "cost and outcomes per model and effort"),
                          ("turns", "the most expensive turns"), ("sessions", "sessions by cost"),
                          ("tasks", "sessions grouped by machine, folder and git branch"),
                          ("agents", "agent types, agent runs and workflows"),
                          ("routing", "defined against actual model and effort"),
                          ("features", "flags, workflows, skills, slash commands, effort"),
                          ("efficiency", "cache use, rebuilds and context sizes")):
        command(name, _cmd_report, summary, ranged, as_json)
    command("session", _cmd_session, "one session, turn by turn", no_sync, as_json).add_argument(
        "id", metavar="ID", help="session id or a unique prefix of it")
    command("doctor", _cmd_doctor, "state of the data and of the configured machines", no_sync, as_json)
    _add_prices_commands(command("prices", _cmd_prices, "the price table in use; set or unset a price", as_json))
    export = command("export", _cmd_export, "rows as CSV or JSON", ranged)
    export.add_argument("what", choices=("calls", "turns", "sessions"))
    export.add_argument("--format", choices=("csv", "json"), default="csv")
    export.add_argument("--out", metavar="FILE", help="write to this file (default: stdout)")
    _add_machines_commands(command("machines", _cmd_machines_list, "list, add or remove machines"))
    serve = command("serve", _cmd_serve, "the dashboard on 127.0.0.1")
    serve.add_argument("--port", type=int, default=8377)
    serve.add_argument("--no-open", action="store_true", help="do not open a browser")
    _add_service_commands(command("service", _cmd_service_status, "keep the dashboard running after login (macOS)"))
    html = command("html", _cmd_html, "write the dashboard to a file", no_sync)
    html.add_argument("--out", metavar="FILE", help="default: dashboard.html in the data folder")
    html.add_argument("--days", type=int, metavar="N", help="the last N days (default 7)")
    html.add_argument("--open", action="store_true", help="open the file in a browser")
    return parser


def _add_machines_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", metavar="ACTION")
    actions.add_parser("list", help="configured machines and their last sync")
    add = actions.add_parser("add", help="add a machine that is read over ssh")
    add.add_argument("name", metavar="NAME")
    add.add_argument("target", metavar="SSH_TARGET")
    add.set_defaults(run=_cmd_machines_add)
    remove = actions.add_parser("remove", help="remove a machine from the config")
    remove.add_argument("name", metavar="NAME")
    remove.set_defaults(run=_cmd_machines_remove)


def _add_prices_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", metavar="ACTION")
    change = actions.add_parser(
        "set", help="set the price of a model", description="Write a price to the config and compute all costs again. "
        "Rates are USD per million tokens. A cache rate that is not given keeps its built-in value, or costs the "
        "input rate when the built-in table does not have this prefix.")
    change.add_argument("prefix", metavar="PREFIX", help="the start of the model id; the longest match wins")
    for key, meaning in (("input", "input tokens"), ("output", "output tokens"), ("cache_read", "cache read tokens"),
                         ("cache_write", "cache write tokens"),
                         ("cache_write_1h", "1-hour cache write tokens (default: as --cache-write)"),
                         ("long_over", "context size above which the two long-context factors apply"),
                         ("long_in_mult", "long-context factor for input and cache"),
                         ("long_out_mult", "long-context factor for output"), ("fast_mult", "fast-mode factor")):
        change.add_argument("--" + key.replace("_", "-"), type=float, metavar="N", help=meaning,
                            required=key in ("input", "output"))
    change.set_defaults(run=_cmd_prices_set)
    unset = actions.add_parser("unset", help="remove a price that was set")
    unset.add_argument("prefix", metavar="PREFIX")
    unset.set_defaults(run=_cmd_prices_unset)


def _add_service_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", metavar="ACTION")
    install = actions.add_parser("install", help="write the launchd agent file and load it")
    install.add_argument("--port", type=int, default=8377)
    install.set_defaults(run=_cmd_service_install)
    actions.add_parser("status", help="whether it is installed, loaded and running")
    actions.add_parser("remove", help="unload it and delete the file").set_defaults(run=_cmd_service_remove)


def _with_default_command(argv: Sequence[str]) -> List[str]:
    """Options without a command belong to the overview, except the options of the program itself."""
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        return ["overview"] + list(argv)
    return list(argv)


def _end_now(number: int, frame: Any) -> None:
    """End the program at once, through its exit functions: one of them removes the records that a sync read.

    A plain exit would first wait for the threads of a sync, and those wait for ``ssh`` for up to an hour.
    """
    atexit._run_exitfuncs()
    sys.stderr.flush()
    os._exit(128 + number)


def end_on_signals() -> None:
    """Make SIGTERM and SIGHUP end the program as ``_end_now`` says. Python's own answer leaves the records of a
    sync that runs in the temporary folder."""
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), _end_now)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run one command. Return the exit status."""
    if argv is None:
        end_on_signals()  # only as the program: a caller that passes arguments keeps its own handlers
    args = _parser().parse_args(_with_default_command(sys.argv[1:] if argv is None else argv))
    try:
        with contextlib.ExitStack() as args.cleanup:
            status = args.run(args)
        sys.stdout.flush()
        return status
    except BrokenPipeError:
        # The reader (such as `head`) closed the pipe. Point stdout elsewhere so that the exit flush stays quiet.
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, sys.stdout.fileno())
        finally:
            os.close(null)
        return 0
    except KeyboardInterrupt:
        return 130
    except (CliError, OSError, sqlite3.Error) as error:
        _warn("agentledger: %s" % text(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
