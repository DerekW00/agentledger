# agentledger: design

## 1. Purpose

A local monitor for AI coding agents. It reads the transcripts that Claude Code, Codex CLI and Antigravity already write, on one or more machines, and answers these questions, most important first:

1. What did I spend, on which machine, tool, model and effort level?
2. Is my routing working: does the model and effort that I defined do the work?
3. Where can I save (cache rebuilds, oversized contexts, expensive turns)?
4. What did each model and effort level produce (turn outcomes, agent runs), and what do features cost (subagents, workflows, skills, slash commands, effort modes)?

Not goals: billing-grade accounting, quality scoring, calls to any provider API, writes to any transcript, a hosted service.

## 2. Shape

```
 machine A (hub)                         machine B, C ... (remote)
 ┌──────────────────────────────┐        ┌──────────────────────────┐
 │ cli ── sync ── collector ────┼─ ssh ──┼─▶ python3 - (collector)   │
 │          │        (local)    │◀ JSONL ┼── reads transcripts only  │
 │          ▼                   │        └──────────────────────────┘
 │   SQLite store ── reports ── terminal tables
 │          └──────── server ── local dashboard page
 └──────────────────────────────┘
```

- **Collector**: one self-contained Python file, standard library only, Python 3.8+. Reads transcripts, prints normalized records as JSON lines. It never writes a file.
- **Hub**: any machine with the package installed. It runs the collector locally and on each configured remote (`ssh <target> python3 - <args>`, collector source on stdin). A remote needs only `ssh` and `python3`: nothing is installed and nothing is written there.
- **Store**: one SQLite file on the hub. Rows stay after the tools delete old transcripts.
- **Reports**: terminal tables and one self-contained HTML page (inline CSS, JS and data; no network requests).

Every install is a hub for itself. A machine with no remotes configured reports its own usage only.

Hub requirements: Python 3.9+, SQLite 3.33+. No third-party packages.

## 3. Record contract (collector output)

One JSON object per line. `k` names the kind. `ts` is UTC epoch seconds (float). Absent values are `null`. Every record except `hello`, `file` and `bye` also carries `tool` (`"claude"`, `"codex"` or `"antigravity"`).

```
hello   {k, schema:1, collector, host, now, py, since}
file    {k, tool, path, size, mtime, lines, bad_lines, skipped}          # after the records of that file
bye     {k, files, records, warnings:[str], elapsed}                     # last line; absent = incomplete run

call    {k, tool, id, thread, prompt, ts,
         model, req_model, effort,
         in, cr, cw, cw1h, out, think,        # token counts, see 3.1
         speed, stop, tools, skill}
prompt  {k, tool, id, thread, ts, origin, root, text, chars, command, flags:[str]}
thread  {k, tool, id, kind, parent, spawn, run, agent_type, label, phase,
         cwd, branch, entry, version, title, first_ts, last_ts, reported_cost, stub}
spawn   {k, tool, id, thread, call, prompt, ts, kind, agent_type, req_model, req_effort,
         background, label, run, child, status}
run     {k, tool, id, thread, name, status, agents, duration_ms, start_ts}
event   {k, tool, id, thread, prompt, ts, type, n, s}
limit   {k, tool, id, name, scope, plan, window_min, used, resets_at, ts}   # section 3.5
definition {k, tool, id, scope, name, model, effort, path, mtime}        # section 3.4
```

Every non-control record except `definition` also carries its source: `mirror` (the mirror folder name, or `null`; see 4.1) and `src_ts` (first timestamp found in the source file). The hub adds `machine`.

### 3.1 Token fields

| Field | Meaning |
|---|---|
| `in` | input tokens that were not read from or written to the cache |
| `cr` | cache read tokens |
| `cw` | cache write tokens at the default lifetime (Claude 5-minute; Codex cache write) |
| `cw1h` | cache write tokens at the 1-hour lifetime (Claude only) |
| `out` | output tokens, thinking or reasoning included |
| `think` | the thinking or reasoning part of `out` |

Context size of a call: `ctx = in + cr + cw + cw1h`.

### 3.2 Identity

| Record | Claude Code | Codex |
|---|---|---|
| `call.id` | `message.id` | `response_id` of the usage record |
| `prompt.id` | `promptId` (lines in agent transcripts carry the prompt ids of the parent session) | `turn_id` |
| `thread.id` | `sessionId`, or `agentId` for agent transcripts | thread id from `session_meta` |
| `spawn.id` | `tool_use` block id | `<thread id>:<call_id>` |
| `event.id` | line `uuid` plus a suffix when one line yields several events | `<turn id>:end` and `<turn id>:aborted` for the end of a turn; `<thread id>:` plus the item id or the timestamp for every other event |

Antigravity records take their ids from the conversation id and the step number (section 4.3). These ids are the only dedup keys. The same record can arrive from several files and several machines (section 5.2). A Codex turn id is unique across threads, so the end of a turn that a second rollout file repeats is stored once.

### 3.3 Enumerations

- `thread.kind`: `main`, `agent`, `workflow_agent`, `guardian` (Codex review threads).
- `prompt.origin`: `human`, `notification` (background task result, scheduled task), `peer` (message from another session), `auto` (automatic continuation or wake-up), `task` (a turn of a Codex agent thread), `unknown`.
- `spawn.kind`: `agent` (Claude Agent or Task tool), `workflow` (Claude Workflow tool), `codex_agent` (Codex `spawn_agent`), `antigravity_agent` (Antigravity `invoke_subagent`).
- `event.type`: `interrupt`, `tool_error`, `denial`, `api_error`, `compaction`, `pr_link`, `turn_end`, `skill`.
- `prompt.flags`: `workflow_keyword` (the prompt opted into multi-agent workflows by keyword), `ultra_effort`.

### 3.4 Definition records

A `definition` says which model and effort the user has set, so that reports can compare it with what ran.

- `scope` is `agent` (one agent definition file; `name` is the agent type) or `default` (the user's default for main sessions; `name` is `main`).
- `id` is `<scope>:<name>`. `model` and `effort` are the values as written, or `null`, masked like prompt text and cut at 100 characters. `path` is the file, `mtime` its change time.
- The collector emits every definition on every run, whatever `since` is. A definition has no `mirror` and no `src_ts`.
- The hub keeps the history of each definition per machine (section 5.1), so that a report can use the definition that was in force when a call ran.

### 3.5 Limit records

One reading of a plan limit: `used` percent (0 to 100) of a window of `window_min` minutes that ends at `resets_at`. `name` names the limit of the tool (`weekly`, `5 hours`, or `weekly, NAME` for a limit of one model family, whose name is `scope`). Providers give the end of one window with some seconds of difference, so `resets_at` is rounded to the minute. The id is made of name, end and time. A provider can start a new window before the end of the old one; the old window then ends in the report where the new one starts, so no call counts in two windows of one limit.

## 4. Parsing rules

General: unknown line types and unknown keys are ignored. A line that fails to parse counts in `bad_lines`. A file that cannot be opened or decompressed yields a `file` record with `skipped` set. A folder that cannot be listed, and a folder that is a symbolic link, gives a line in `bye.warnings` (`folder not read: <path> (<reason>)`); links to folders are not followed. A transcript is read only when it is a regular file: a symbolic link, a FIFO or a device under a transcript folder yields a `file` record with `skipped` set to `not a regular file` and is never opened for its content, so a planted link cannot make the collector read another file and a FIFO cannot make it wait. The hub shows both as notes of the sync (section 7). The collector never raises on bad input.

### 4.1 Claude Code

Root: `$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects`.

| Path under `<project>/` | Meaning |
|---|---|
| `<session>.jsonl` | main thread |
| `<session>/subagents/agent-<id>.jsonl` (+ `agent-<id>.meta.json`) | agent thread |
| `<session>/subagents/workflows/<runId>/agent-<id>.jsonl` (+ meta) | workflow agent thread |
| `<session>/workflows/<runId>.json` | workflow run summary (`run` record) |
| `agent-<id>.jsonl`, `workflow-agent-<id>.jsonl` directly in the project folder | agent threads in a mirror folder |

`journal.jsonl` files are not transcripts.

**Mirror folders.** A project folder whose name starts with `ssh-` holds copies of sessions that ran on another machine (the desktop app copies them, byte for byte). Records from it carry `mirror` = the folder name.

**Speed.** Only these line types are parsed: `assistant`, `user`, `system`, `attachment`, `custom-title`, `ai-title`, `pr-link`, `cost-state`. A cheap substring test on the raw line (`"type":"assistant"` and so on) runs before `json.loads`. If a non-empty file yields no parsed line with the test on, the file is read again without it.

**assistant lines**

- Skip when `message.model` is `<synthetic>` or `isApiErrorMessage` is true; the latter yields an `api_error` event.
- One `call` per `message.id` per file. The same id repeats on several lines (one per content block) with the same usage: keep the line with the largest token total; count `tool_use` blocks across all lines into `tools`.
- Tokens from `message.usage`: `in = input_tokens`, `cr = cache_read_input_tokens`, `cw1h = cache_creation.ephemeral_1h_input_tokens`, `cw = cache_creation_input_tokens - cw1h`, `out = output_tokens`, `think = output_tokens_details.thinking_tokens`. `usage.iterations` is ignored.
- `model = message.model`, `req_model = requestedModel`, `effort = effort`, `speed = usage.speed`, `stop = message.stop_reason`, `skill` = the skill attribution of the line.
- `thread` = `agentId` when present, else the line's `sessionId` (not the file name: a file can hold lines copied from an earlier session).
- `prompt` = the prompt id of the nearest earlier prompt line in the file (see user lines).
- `tool_use` blocks: `Agent` or `Task` gives a `spawn` (`agent_type = input.subagent_type`, `req_model = input.model`, `req_effort = input.effort`, `background = input.run_in_background`, `label = input.description`). `Workflow` gives a `spawn` of kind `workflow` (`label` = workflow name). `Skill` gives a `skill` event (`s = input.skill`).

**user lines**

A *prompt line* is a `user` line that has no `tool_result` block, is not a compact summary (`isCompactSummary`) and is not an interrupt marker.

- A prompt line sets the current prompt id from its `promptId` (fallback: its `uuid`). Tool result lines do not change it. In an agent transcript the ids are those of the parent session. With this rule an agent that runs in the background stays with the prompt that started it, and a follow-up message to an agent moves its later calls to the prompt that sent the message.
- A main transcript gives one `prompt` record per prompt id. An agent transcript gives none: the parent's transcript has them. Several lines can share one prompt id; the record takes `origin`, `ts` and `text` from the first line whose origin is `human`. With no such line it takes them from the first line with another known origin, else from the first line that is not `isMeta`, else from the first line.
- `origin`: from the line's `origin.kind` (`human`; `task-notification` → `notification`; `peer`; `auto-continuation` → `auto`). Text that starts with a machine wrapper (`<task-notification>`, `<scheduled-task>`, `<relay>`, `<wake>`, `<side-sessions-event>`, `<ci-monitor-event>`) is never `human`. With no `origin` key: `unknown` when `isMeta` is set, or when an earlier user line of the file has the key; else `human` (older and headless transcripts). Only earlier lines count, so that the answer for a line does not change while the file grows.
- `root` = `turnPromptId` when it names another prompt.
- `text`: the first 200 characters of the typed text, with leading `<system-reminder>` blocks and command wrappers removed, whitespace collapsed and secrets masked (section 9). `chars` = the length before the cut. `command` = the slash command, when the prompt is one (`<command-name>`).
- Tool result lines: `is_error: true` gives a `tool_error` event (`s` = tool name, resolved through the `tool_use` id). `toolDenialKind` gives a `denial` event (`s` = the kind). For an `Agent` or `Workflow` call, `toolUseResult` gives `spawn.child` (`agentId`), `spawn.status` and `spawn.run` (`runId`).
- A background agent or workflow first has a launch status (`async_launched`). Its end comes later, in a message that starts with `<task-notification>` (as a user line, or as an attachment of type `queued_command` or `task_status`). The fields `tool-use-id`, `task-id` and `status` before the summary of that message give the final `spawn.status` (`completed`, `failed`, `stopped`, `killed`). The rest of the message is the agent's own text and is not read. A launch status that sits in lines copied from an earlier session is stored as `null`, so that it cannot replace the final status from the session's own file.
- Text that starts with `[Request interrupted by user`, or `interruptedByCancel`, gives an `interrupt` event.

**Other lines**

- `attachment` with type `workflow_keyword_request` or `ultra_effort_enter`: add the flag to the current prompt (the attachment follows its prompt line, same timestamp).
- `system`: `compact_boundary` gives `compaction` (`n = compactMetadata.preTokens`, `s = trigger`); `api_error` gives `api_error`; `turn_duration` gives `turn_end` (`n = durationMs`).
- `custom-title`, `ai-title`: `thread.title` (custom wins).
- `pr-link`: `pr_link` event (`s = prUrl`, `n = prNumber`).
- `cost-state`: `thread.reported_cost = totalCostUSD` of the last such line. Used only by `doctor` as a cross-check.

**Thread records.** One per file for the file's own thread: `kind` from the path; `parent` = the session id (folder name, or the lines' `sessionId` in a mirror folder); `spawn = meta.toolUseId`; `agent_type = meta.agentType`; `label = meta.description`; `phase = meta.workflowPhase`; `run` from the path; `entry` (`entrypoint`) and `version` from the first line that has them; `cwd` and `branch` are the values on the most lines of the file (with equal counts, the later one), because a session can start in one folder and do its work in another. A detached checkout has the branch `HEAD`. For every other thread id that calls in the file refer to, one stub record (`stub: 1`).

### 4.2 Codex CLI

Roots: `$CODEX_HOME` or `~/.codex`, folders `sessions/` and `archived_sessions/`, files `rollout-*.jsonl` and `rollout-*.jsonl.zst`. Each line is `{timestamp, type, payload}`.

- `.zst` files: decompress with `compression.zstd` (Python 3.14+), else the `zstandard` module, else the `zstd` program; with none, skip the file and say so.
- `session_meta` (first in file): `thread.id = payload.id`; `kind` from `thread_source` and `source` (`user` → `main`; subagent spawn → `agent`; guardian → `guardian`); `parent` = `parent_thread_id` or `source.subagent.thread_spawn.parent_thread_id`; `agent_type = agent_role`; `label = agent_path`; `entry = originator`; `cwd`; `version = cli_version`.
- `turn_context`, `thread_settings_applied`, `configuration_update`: set the current model and effort.
- `token_usage_record`: one `call`. `id = response_id`, `prompt = turn_id`, `model = payload.model` or the current model, `effort` = current effort. From `payload.usage`: `cr = cached_input_tokens`, `cw = cache_write_input_tokens`, `in = max(0, input_tokens - cr - cw)`, `out = output_tokens`, `think = reasoning_output_tokens`.
- A file with no `token_usage_record` (older CLI): use `event_msg` `token_count` `info.last_token_usage`, skipping an event whose `total_token_usage` equals the previous one. `id = <thread>:<timestamp>`. A file with one usage record or more uses none of its `token_count` events. Measured on 1,723 rollout files: none had only such events next to records, and 7 had exactly one before the first record; in 6 of those 7 it repeated totals carried over from the file that the thread continues, so to count it would count tokens twice.
- `event_msg` `task_started`: one `prompt` (`id = turn_id`, `root = root_turn_id` when different, `origin` = `human` in a main thread, `task` in an agent thread). `text` from the `UserMessage` item of that turn. A turn of a main thread that has no `UserMessage` item was started by the tool (a scheduled wake-up, a recovery, a resumed task): its `origin` is `auto`.
- `task_complete`: `turn_end` (`n = duration_ms`, `s` = error kind if any). `turn_aborted`: `interrupt` (`n = duration_ms`, `s` = the reason).
- `item_completed` with a failed `CommandExecution` (`status` failed or non-zero `exit_code`), or an MCP or dynamic tool call with `error`: `tool_error`. An item with the status `declined`, `denied` or `rejected` is a `denial` event (`s` = the status) and no `tool_error`.
- `session_meta.payload.git.branch`, when present, is `thread.branch`.
- `compacted`: `compaction`.
- `spawn_agent` call: `spawn` with `agent_type`, `req_model = model`, `req_effort = reasoning_effort`, `label = task_name`. `spawn.child` is the thread id in the `SubAgentActivity` item whose id is the call id of the spawn, and stays empty without such an item: the hub then finds the spawn of a child thread and keeps it in `threads.spawn` (section 5.3). Codex spawns have no status.
- `rate_limits` of a `token_count` event gives one `limit` record (section 3.5) for `primary` and one for `secondary`, when they have a percent, a window length and an end. In one file, a reading is kept when the percent or the end differs from the reading before it, and the last one is always kept, because it says how new the figure is. A `limit_name`, or a `limit_id` other than `codex`, becomes the `scope`. Credit fields are not read (section 11).

### 4.3 Antigravity

Roots: `~/.gemini/antigravity` and `~/.gemini/antigravity-cli`. A conversation is a folder `brain/<id>/`. Its steps are in `.system_generated/logs/transcript_full.jsonl`, and again in `transcript.jsonl`. Measured: both files hold every step with the same token counts. The collector reads `transcript_full.jsonl`, or `transcript.jsonl` when the first is missing. The files under `chunks/` are the same bytes cut at a fixed size, often inside a line, so they are never read. `thread.entry` is the root folder name (`antigravity` or `antigravity-cli`).

- A line with `type` `PLANNER_RESPONSE` and `source` `MODEL` is one `call`: `id = <conversation id>:<step_index>`, `thread = <conversation id>`, `ts` from `created_at`, `in = input_tokens`, `cr = cache_read_tokens`, `out = output_tokens`, `tools` = the number of `tool_calls`. Measured: `input_tokens` does not include the cache reads, so nothing is subtracted. The other token fields are 0: the format has no cache write count and no thinking count.
- The format has no effort key: the effort is the last part of the model value (`<model>-high`). When the value ends with `-minimal`, `-low`, `-medium`, `-high`, `-xhigh` or `-max`, `effort` is that word and `model` is the value without it. Otherwise `model` is the value as written and `effort` is `null`.
- A step that repeats inside the file gives one `call` per `(conversation, step_index)`: the copy with the largest token total.
- A line with `type` `USER_INPUT` and `source` `USER_EXPLICIT` is one `prompt` (`origin` `human`; the text inside `<USER_REQUEST>` when that wrapper is present). A later call belongs to the nearest earlier prompt.
- A line with `type` `GENERIC`, `source` `MODEL` and `status` `ERROR` is a `tool_error` event. The format has no tool name, so `s` is `null`.
- One `thread` per conversation. The format has no folder and no branch. Its kind is `main`, with one exception: a conversation with no `USER_EXPLICIT` prompt whose first step (the lowest `step_index`) is a line of type `SYSTEM_MESSAGE` and source `SYSTEM` that names a `sender=<conversation id>` is the conversation of a subagent. Its kind is `agent` and its `parent` is that sender (a conversation that names itself stays `main`). Its calls have `prompt` `null`: the hub gives them the prompt of the spawn (section 5.3). The task text of a subagent is not a prompt of the user and is never stored.
- A tool call `invoke_subagent` in a `PLANNER_RESPONSE` line yields one `spawn` of kind `antigravity_agent` per agent it starts: either the call's own flat arguments, or each item of its `Subagents` list. `id = <conversation id>:<step_index>:<n>` with `n` the position among the spawns of that line from 0, `call` = the call of that line, `prompt` = its prompt, `agent_type` = the argument `TypeName`, `label` = `Role`, `req_model` = `Model` as written (an alias of the tool such as `pro`, not a model id), `req_effort` `null`. The other spawn fields are `null`. The task text (`Prompt`) is not read.
- `spawn.child`: a later `GENERIC` line with status `DONE` names the conversations of the spawns that still wait for one, in the order of the calls, for each line that starts with `Created the following subagent:` or `Created the following subagents:` followed by an object or a bracketed list of objects with a `conversationId`. A tool result that only quotes these words (a search hit, a file that holds them) is not such a line. Only an id in UUID form counts. A created line or entry without a readable id uses up its spawn, whose `child` stays `null`. An entry that is not JSON also ends its list, because the start of the next one is unknown. A `GENERIC` line with status `ERROR` closes the spawns of the first waiting `invoke_subagent` call only when the last model step called nothing but `invoke_subagent`. An id that already has a spawn is ignored. Measured on one machine: 20 of 81 conversations were subagents; each was named by exactly one created line, its first line named that parent as sender, and the k-th created line belonged to the k-th call in all 20; the words stood at the start of a line in all 20 and were in none of the other 6,656 lines. No failed `invoke_subagent` call and no subagent of a subagent was found, so the rule for errors is a guess. The `Subagents` list and the bracketed result were not part of this measurement.
- No other file under `~/.gemini` is opened or listed: the folder also holds credentials.

### 4.4 Definitions and Claude's plan limits

Claude Code writes no plan limit into a transcript. It keeps its last reading in `.claude.json` (in the home folder, or in `$CLAUDE_CONFIG_DIR` when that is set), under `cachedUsageUtilization`: the time `fetchedAtMs`, the windows `five_hour` and `seven_day`, and in `limits` the weekly limits of one model family. The collector makes `limit` records of these and takes no other key: the file also holds account data. A file that cannot be read gives a warning with its path only.

| Tool | Scope | Source | Keys read |
|---|---|---|---|
| claude | `agent` | `agents/*.md` in `$CLAUDE_CONFIG_DIR` or `~/.claude` | front matter `name`, `model`, `effort` |
| claude | `default` | `settings.json` in the same folder | `model`, `effortLevel` |
| codex | `agent` | `agents/*.toml` in `$CODEX_HOME` or `~/.codex` | `name`, `model`, `model_reasoning_effort` |
| codex | `default` | `config.toml` in the same folder | top-level `model`, `model_reasoning_effort` |

No other key and no prompt text goes into a record: a settings file can hold secrets. A file that cannot be read gives a warning with its path only, never with a part of its content. Front matter and TOML are read with a small line reader for plain `key = value` and `key: value` lines (Python 3.8 has no TOML module); a key below a TOML table header or inside a multi-line string does not count. Only the first 256 KB of a file are read. A file name that starts with a dot or does not end with `.md` (Claude) or `.toml` (Codex) is not a definition, so backup copies give no record. An agent file gives a record also when it sets no model; a default file gives one only when it sets a model or an effort. Project-level and plugin agent files are not read in this version.

## 5. Store

SQLite file `$XDG_DATA_HOME/agentledger/ledger.db` (default `~/.local/share/agentledger/`), mode 0600. Config `$XDG_CONFIG_HOME/agentledger/config.ini`. `AGENTLEDGER_HOME` overrides both (used by tests).

### 5.1 Tables

`src/agentledger/schema.sql` is the source of truth. One table per record kind (`calls`, `prompts`, `threads`, `spawns`, `runs`, `events`, `limits`) with the fields of section 3 plus `machine`, `mirror`, `src_ts`; primary key `(tool, id)`. Token columns are `in_tok`, `cr_tok`, `cw_tok`, `cw1h_tok`, `out_tok`, `think_tok`. `prompts.flags` is a sorted, comma-separated string. Also, in short form:

```
machines(name PK, kind, target, last_ok_at, last_try_at, last_status, remote_now, collector, py,
         last_full_at, notes)   # the last read of every file; what the last complete sync could not read (JSON list)
files(machine, path, tool, size, mtime, lines, bad_lines, skipped, seen_at, PRIMARY KEY(machine, path))
prices(pattern PK, input, output, cache_read, cache_write, cache_write_1h,
       long_over, long_in_mult, long_out_mult, fast_mult, source, as_of)
mirror_alias(mirror PK, machine)
meta(key PK, value)            # schema version, price table hash, unfinished_sync, claude_plan and antigravity_plan (last request), plan_notified (what was shown),
                               # definitions_read:<machine>
definitions(machine, tool, id, first_seen, last_seen, since, until, mtime, scope, name, model, effort, path,
            current, PRIMARY KEY(machine, tool, id, first_seen))
```

`definitions` is not merged by the rule of section 5.2. It keeps history: one row is one span of time in which a definition of one machine had one model and one effort. On each complete run of a machine:

- A definition that the run reports with the same model and effort as its current row keeps that row (`last_seen`, `mtime`, `path`, `scope` and `name` are updated). A change of the file that leaves both values alone starts no new row.
- With another model or effort, the current row ends (`until`, `current = 0`) and a new row starts at the same time: the change time of the file, but not before the hub last saw the old row (a file can be put back with an old change time), and not in the future.
- A definition that the run does not report ends at its `last_seen`. When it comes back, a new row starts: at the change time of its file, but not before the last run of that machine, which did not see it.
- The same holds for a definition that a run reports for the first time while the machine was read before: it was not in force at the run before.
- When one run reports an id twice (two files with one `name`), the file that changed last counts.

A row is *in force* from `since` until `until`; `until` is `NULL` while it is. Before the first row of a definition nothing is known: at the first run of a machine a row starts at the change time of its file, because the tool cannot know what the file said before. `first_seen` and `last_seen` are hub times.

Derived columns, filled after each sync: `calls.cost`, `calls.root_prompt`, `events.root_prompt`, `prompts.root_prompt`, `threads.root_thread`, `threads.root_prompt`, and for Codex threads `threads.spawn`.

**Upgrades.** `meta` holds the schema number of the store. `connect` runs the steps from that number to the current one (`_UPGRADES` in `store.py`) in one transaction: all of them, or none. A step is never changed after its release and never drops rows, because the store can be the only place that still has a call: the tools delete old transcripts. A change of `schema.sql` therefore needs a new number and a step, and a test compares an upgraded store with a new one.

### 5.2 One record, many sources

Measured on real data: the same message id sits in more than one file for about one id in five (sessions that start from a copy of an earlier one), and every remote session is copied to the hub's mirror folders.

Rule: a record is stored once. When a second copy arrives, one copy wins, and the other copy only fills fields that the winner leaves empty. The winner is, in order:

1. a call with tokens over a call with all token fields zero; a full thread over a stub;
2. a non-mirror source over a mirror;
3. for calls, the copy with the larger token total (a transcript that was read while a response was being written has a partial count);
4. the older source file (`src_ts`);
5. the copy from the machine whose name sorts first; for one machine, the copy that was read last.

`machine` and `mirror` follow the winning copy. In the store, `mirror` is `<reporting machine>:<folder>`. A record from a mirror folder never takes the name of the machine that reported it. When a mirror copy and a non-mirror copy of one record meet, the store notes which machine the mirror folder belongs to (`mirror_alias`), unless that machine is the reporter. Mirror-only rows take that machine's name; with no match yet they show as `mirror:<first 12 characters of the folder name>` and are renamed when a match appears. The final state does not depend on the order in which machines are read.

### 5.3 Derivation (after each sync, idempotent)

- `threads.root_thread`: follow `parent` to the top.
- `threads.first_ts`, `threads.last_ts`: from the thread's calls and prompts, when it has any.
- `prompts.root_prompt`: for a `human` prompt, itself. For every other origin: the root prompt of `root`, if `root` is set and known; else the latest earlier `human` prompt in the same thread (for a Codex agent thread: in its root thread); else none.
- `calls.root_prompt`, `events.root_prompt`: the root prompt of their `prompt`. If that prompt is not in the store: for a row of an agent thread, the prompt that started the thread (next item; an agent can work on after the user's next prompt); else the latest earlier `human` prompt in their root thread; else none.
- The prompt that started an agent thread: the root prompt of the prompt of its spawn. Its spawn is the one that the thread names (`threads.spawn`), else one that names the thread (`spawn.child`), else the `workflow` spawn with the thread's `run`. A run that was resumed has several such spawns: the thread belongs to the last one before its first call, and to the first one when it has no call. Of several spawns that name one thread, the first by time that has a stored prompt counts. A spawn that an agent made can have no stored prompt: then the thread was started by the root prompt of the thread that made the spawn. This goes up from agent to agent and stops when two agents name each other.
- `threads.root_prompt` (agent threads): the root prompt of the stored prompt of the thread's first call; else the prompt that started the thread; else the latest earlier `human` prompt in its root thread.
- `threads.spawn` (Codex threads; the collector gives none): the spawn that started the thread. A child that a spawn names (`spawn.child`) belongs to that spawn. Every other child is matched by its parent thread and its label: the `agent_path` of the child ends with `/<task_name>` of the spawn, the longest name first. One spawn gets at most one child and one child at most one spawn; a child never goes to a spawn that started after it; of several spawns with the same name, the children go to them in the order of their start times. A row without a time fits every other row and is used last. `spawn.child` holds only what a transcript says, so these guesses are made again on each run and a child that arrives late gets its own spawn.
- `calls.cost`: section 6.

A **turn** is one `human` prompt plus everything it caused: the main thread's calls until the next human prompt, every agent and workflow it started (also when they finish later), and continuations that a background result triggered. Calls with no root prompt are reported as "no prompt".

## 6. Prices and cost

Cost is the API list price of the tokens. For a subscription plan it is an equivalent, not a bill. The page and the tables say so.

`cost = (in·p_in + cr·p_cr + cw·p_cw + cw1h·p_cw1h + out·p_out) / 1e6`, times `fast_mult` when `speed` is `fast`; when `ctx > long_over`, input-side rates times `long_in_mult` and output times `long_out_mult`.

A model matches the longest `pattern` that is a prefix of its id. A model with no match has `cost = NULL`; its tokens are reported as unpriced, never guessed. A model id that contains `-tiered` is sold on another price list than the model without that part, so it takes only a pattern that contains `-tiered` too: without one it is unpriced, and `agentledger prices set` gives it a price.

Built-in table (USD per million tokens, list prices read 2026-12-22 from the providers' pricing pages; overridable in config):

| Pattern | in | out | cache read | cache write | write 1h | long context | fast |
|---|---|---|---|---|---|---|---|
| claude-fable-5-2 | 8 | 40 | 0.20 | 10 | 16 | | ×2 |
| claude-opus-5-6, claude-opus-5-5 | 4 | 20 | 0.20 | 5 | 8 | | ×2 |
| claude-sonnet-5-6, claude-sonnet-5-5 | 2 | 10 | 0.10 | 2.50 | 4 | | |
| claude-haiku-5-5 | 0.10 | 0.50 | 0.01 | 0.125 | 0.20 | over 100k: ×5 in, ×5 out | |
| gpt-6.3-astra, gpt-6.2-astra | 8 | 40 | 0.40 | 10 | | over 272k: ×2 in, ×1.5 out | |
| gpt-6.2-sol, gpt-6.1-sol | 2 | 10 | 0.10 | 2.50 | | same | |
| gpt-6.1-terra | 1 | 5 | 0.05 | 1.25 | | same | |
| gpt-6-luna | 0.10 | 0.50 | 0.01 | 0.125 | | same | |
| gemini-4-neon | 3 | 15 | 0.15 | 3.75 | | | |
| gemini-4-hydrogen | 1.50 | 7.50 | 0.075 | 1.875 | | | |

A price in the config (`[price:PREFIX]`, written by `agentledger prices set` or by hand) replaces or adds one row. For a prefix of the built-in table, the rates that are not given keep their built-in values. For a new prefix, `input` and `output` are required, and a cache rate that is not given is the input rate: no discount is taken for granted. `prices set` prints what applies to each rate that was left out. A rate or factor above 1,000,000 and a `long_over` above 10^12 are refused, in the command and in a config file written by hand. The tool never reads a price from the network.

Costs are stored per call and recomputed for all rows when the price table changes. A price change has two steps (the table, then the costs); it sets the same note in `meta` as a sync (section 7), so that an end between the steps is put right by the next sync.

## 7. Sync

`sync` runs all machines in parallel, one transaction per machine.

- Local: run the collector file with the hub's own Python, as a child process.
- Remote: `ssh -C -a -x -T -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 -o ClearAllForwardings=yes -o PermitLocalCommand=no -- <target> python3 - --since <t>` with the collector source on stdin. `<target>` comes from config; a target that starts with `-` is refused. The options turn off agent, X11 and port forwarding and local commands, whatever the user's `ssh` config says for that host: a sync needs none of them, and a remote machine must not get the use of the user's keys.
- Incremental: the collector reads only files that changed at or after `since`, and reads each of those whole. The change time of a file is the later of its mtime and its ctime: a file that was copied to the machine keeps the mtime of its source, and only its ctime says when it arrived. (Measured: about 1 file in 15 on one machine and 1 in 5 on another arrived more than an hour after its mtime.) `since` is the remote clock value (`hello.now`) of the last complete sync minus 300 seconds. First sync reads everything (or `--days N`). `--days` limits a first read and a `--full` read. On any other read it never moves the limit past the stored position, so what is new since the last read is always read.
- The collector's output goes to a private temporary file first and is stored when the run has ended. Text that a remote shell profile prints before the first record is skipped; after that, a line that is not JSON fails the transfer. Limits on what a machine can send: 4 GB of output (more ends that machine's read, and nothing of it is stored), 16 MB per line, and the last 64 KB of the error output of `ssh`, which is read while it runs.
- Each machine is stored on its own. An error while one machine's records are stored is reported for that machine (`failed: ...`) and the other machines go on.
- `SIGTERM` and `SIGHUP` end a command at once and remove the temporary files of a running sync. Ctrl-C ends the collectors that still run.
- One sync at a time: an advisory lock file next to the store. `prices set` and `prices unset` take the same lock; while a sync runs they change the config only, and the stored costs follow at the next sync.
- A price in the config that cannot be used, an unknown machine name and a store with demo data stop a sync before anything is read.
- A sync notes in `meta` that it has started to store, and removes the note after the costs and turns are derived. A sync that failed or was stopped in between leaves the note; the next report command then syncs whatever the age of the data, and `--no-sync` and `doctor` say so.
- A machine whose stored collector version differs from the current one gets a full read on its next sync.
- A machine whose kind or `ssh` target changed in the config is another computer under the same name: its stored position, collector version and full-read time are dropped, so its next sync reads every file, and report commands sync it at once.
- With `store_text = no` the collector sends no prompt text, and every sync removes the previews that earlier syncs stored. SQLite leaves removed text in the unused parts of the file, so the sync then writes the file again (`VACUUM`, and the write-ahead log is emptied). When a reader stops that, the next sync tries again.
- Full read: the change time of a file does not show every way in which a transcript can arrive (a folder that is moved in keeps the times of its files; a folder that could not be read becomes readable; a clock is set back). So each machine gets a read of every file when its last such read is older than `full_read_days` (default 1; 0 turns this off). A machine whose first read had a `--days` limit keeps that limit until `sync --full` runs once.
- Clock: when the clock value of a machine is lower than at its last complete sync, the stored position is dropped, so that the next sync reads every file. A clock value that is not a number from 0 to 10^11 is not stored, with the same result.
- Notes: a complete sync returns, and stores in `machines.notes`, what it could not read: the count of files per reason, the warnings of the collector and of the store, and a clock that went back. A file that was not read counts until a read of every file no longer finds it. The command line prints the notes under the machine, `doctor` and the dashboard show them.
- With `claude_plan_minutes` above 0, a sync of the local machine first runs `claude -p /usage` (no tools, no user settings, no saved session, 45 seconds at most) when the last such run is older than that. Claude Code then renews the reading that the collector takes. With `antigravity_plan_minutes` above 0 it runs `agy usage --output-format json` in the same way, and stores the readings of the answer itself, because Antigravity keeps none in a file. A failure is noted and shown with the limits; it never stops a sync.
- A run without the `bye` line is rolled back and reported; `since` does not move.
- A machine that cannot be reached is reported as skipped. Reports show the age of each machine's data.
- Report commands sync only the machines whose last try is older than `auto_sync_minutes`, each judged by its own time. A try that failed counts, so a machine that is off does not make every command wait.
- Rows are never deleted when a source file disappears.
- Definition records (section 3.4) and the plan reading of Claude are read on every run. They do not count in the number of records that a sync reports as read.
- Timers never use `ssh`. A timer (the dashboard server's own, section 8.3) syncs the local machine only. Remote machines are read when a person runs a command, opens or refreshes the dashboard, or presses its Sync button. An `ssh` key can sit behind a password manager that asks for approval; a prompt must appear only while the person is there.

## 8. Reports

Commands (all report commands take `--days N`, `--machine`, `--tool`, `--json`; they sync first the machines whose data is older than `auto_sync_minutes` unless `--no-sync`; a store with demo data is never synced):

```
agentledger                  today, yesterday, 7 days; by machine, tool, model; data age
agentledger sync [--days N] [--full]
agentledger plan             plan limits: percent used, pace, reset time, past windows
agentledger models           model × effort × role: calls, cost, context per call, cache hit, outcomes
agentledger turns            most expensive turns, with outcome flags
agentledger sessions         sessions by cost;  agentledger session <id>  turn by turn
agentledger agents           agent type × model × effort: runs, cost, first request size, requested vs actual
agentledger tasks            sessions grouped by machine, folder and git branch, with pull request links
agentledger routing          defined against actual model and effort: agent types, and main sessions per day
agentledger features         workflows, keyword opt-ins, skills, slash commands, effort modes
agentledger efficiency       cache hit rate, rebuilds by cause, context sizes
agentledger serve | html     the dashboard page (served on 127.0.0.1, or written to a file)
agentledger service install|status|remove     keep the dashboard server running after login (macOS)
agentledger machines add|remove|list
agentledger prices [set PREFIX --input N --output N ... | unset PREFIX]
agentledger doctor           config, ssh, unpriced models, parse warnings, cost cross-check
agentledger export           csv or json
```

### 8.1 Definitions

- **Role**: `main` for calls in main threads, `sub` for all agent threads.
- **Cache hit rate**: `cr / ctx`, summed.
- **Uncached tokens** of a call: `in + cw + cw1h`.
- **Format change**: a tool can change how it writes its transcripts, and the collector then finds nothing without an error. The page, the overview and `doctor` warn about a machine and tool when, in the last two days, at least 5 transcripts of 20 lines or more changed and there is no call (from three days back), or when at least 20 calls came in and half of them have no input or no output tokens.
- **Rebuild**: a call that is not the first of its thread, with at least 20,000 uncached tokens that are at least half of `ctx`. Cause, first match: `compaction` (a compaction event since the previous call), `model_change`, `idle_over_1h`, `idle_over_5m`, `other`. The *lost* tokens are at most the context of the call before minus what this call read from the cache; the rest is new text. With fewer than 20,000 lost tokens a call is no rebuild. Extra cost of a rebuild = what its lost tokens cost above the cache read rate. The page leaves the rebuilds after a compaction out of its sum: the shorter context makes later calls cheaper, and the store cannot tell how much.
- **Turn outcome flags** (proxies, not quality): `interrupted`, tool errors, API errors, denials, compactions, PR linked, duration, and `maybe_corrected` (the next human prompt in the thread starts with one of a short English list of correction words, and comes at most 30 minutes after the last call of the turn in its own thread before that prompt: calls of agents and calls after the next prompt are not what the user had seen; a prompt that comes before any answer corrects nothing; off when prompt text is not stored). The duration of a turn is the one that the tool recorded for its end or its abort, else the time from the prompt to the last call in its own thread.
- **Lead model of a turn**: the model and effort of the main-thread calls with the most output tokens in that turn.
- **Agent run**: one spawn and its child thread: calls, cost, first request `ctx`, duration, status. "Requested" is what the spawn call asked for; "actual" is what the child's calls show. A run counts once, for its *lead*: the model and effort of the calls that cost most. When the calls without a price hold more tokens than the calls with one, the cost says little, and the lead is the pair with the most tokens, then the most calls. A run *asked for another* model or effort when the spawn call names one and the lead is another: `inherit` asks for nothing, and letter case and outer spaces do not count. The model that an Antigravity spawn asks for is an alias of the tool (`pro`, `flash`) that no model id has to contain: it is shown and never judged. A run with calls on more than one named model is *mixed*; each call still counts for its own model in the sums per model, and the verdicts of the routing check judge the lead.
- **A cost that is not known is not zero.** A turn or an agent run with a call that has no price is left out of medians, 90th percentiles and averages per turn or per run, and the report says how many were left out (`unpriced_turns`, `unpriced_runs`). Their priced part stays in the sums. A share of the cost is `null` when the row has calls and none has a price. The cost check against Claude Code's own record leaves out sessions with a call that has no price.

- **Task**: the sessions of one machine that share a working folder and a git branch. A session counts for the folder and branch of its main thread. Sessions on `main`, `master` or no branch are grouped by folder only. One exception: a folder that had exactly one branch in all stored sessions, and never `main` or `master`, is a worktree of that branch, so its sessions with no branch (a detached `HEAD`, or a tool that did not write the branch) belong to that branch's task. Sessions with no folder (Antigravity) are one task per machine. A task lists the pull request links seen in its sessions. A report names a task by the last part of its folder path, with parent parts where two folders of one machine end alike (worktrees of one repository often do).
- **Routing check**, two parts. Each compares what ran with the definition that was in force at that time (section 5.1), on the machine where it ran. A model matches a definition when the defined name is the whole id or one dash-separated part of it (`opus` matches `claude-opus-5-6`); a trailing `[1m]` and letter case are ignored.
  - *Agent types*: per machine, tool and agent type: the defined model and effort, what the spawn calls requested, and what the agent runs used. Each run has a verdict for the model and one for the effort: `match` (it ran as defined), `override` (the spawn call asked for something else and got it), `mismatch` (neither), or no verdict (no definition known for that time, the definition says `inherit` or nothing, or the transcript does not say what ran). `checked` is the number of runs with a verdict for the model, for the effort or for both.
  - *Main sessions*: per machine and tool: the cost of main-thread calls on the default model, on another model, and with no verdict, in total and per day. "Another model" is not an error: a person can choose a larger model for a hard task. The report shows how much of the cost that is.

Comparisons between models are descriptive. Harder work usually goes to the larger model, so the tables do not show cause.

### 8.2 Dashboard

One HTML page, rendered from the store. Order: plan limits stand after spend. (1) spend: totals, data age per machine, spend over time by model, machine, tool or role; (2) routing check; (3) cache and context: rebuilds by cause, cache hit rate, context sizes, the most expensive turns; then tasks, sessions, the model and effort table, agents and workflows, features, data health. The page opens on the last 7 days. Light and dark themes follow the system.

The page works in two modes. Written by `agentledger html`, it holds its data and makes no request. Served by `agentledger serve`, it loads `/api/dashboard` for the chosen range, machine and tool, shows the state of a running sync, and has a Sync button. The served page keeps these choices and the chart switch in its address (`/?days=30&machine=NAME&tool=NAME&by=effort`), so a reload, a bookmark and the back button keep them. The server renders `GET /` with the range, machine and tool of the address already applied; a value that it cannot use gives the default, never an error.

### 8.3 Server and service

- `agentledger serve` listens on `127.0.0.1` only. A timer syncs the local machine every `auto_sync_minutes`. Opening or refreshing the page starts a sync of all machines, at most once every two minutes; the Sync button always starts one. When another site sent the browser to the page (the request header `Sec-Fetch-Site` is neither `none` nor `same-origin`), the page does not start a sync by itself: a sync can open `ssh`, and only the person at the computer should cause that. The page shows the age of each machine's data and the result of the last sync.
- `agentledger service install` writes one launchd agent file under `~/Library/LaunchAgents` that runs `serve --no-open` after login and restarts it when it stops. The command prints the file path and its content. `service remove` unloads it and deletes the file. `service status` says whether it is loaded and running. Other systems: not in this version.

### 8.4 Plan advice

Each plan limit has one state. The page, the terminal and the notifications all show the state that `plan.plan` gives, so they cannot disagree. First match wins:

| State | When |
|---|---|
| `unknown` | the window ended and there is no reading of the next one |
| `tight` | 90% or more is used. An old reading is enough |
| `unknown` | the reading is older than 5% of the window, and the store has calls for this limit after it |
| `fast` | 50% or more is used, and the pace reaches 100% before the reset |
| `expiring` | the window is a day or longer, the reset is less than 24 hours away, and 30% or more can still be used |
| `room` | everything else |

- The pace is a straight line over day and night. A person who rests at night and at the weekend looks too fast early in the week, so below 50% the pace gives no warning. On the Codex history of one user the first version (a pace above 100% was `tight` from the start) warned at 6% to 27% used and was on for 61% of the time.
- The use of a window is its highest reading. A session that is behind writes older figures: up to 23 points too low in real data.
- The limit of one model family can give no more than the week of the whole tool has left, so its state and its text use the smaller one.
- A tight limit for all models of a tool makes the other limits of that tool tight too: a week with room does not help while the 5-hour limit is used up. A fast pace holds nothing back.
- Without a call after a reading the reading still holds, and the pace is the one up to now. With calls after it, the pace is the one up to the reading.
- Order: expiring (nearest reset first), room (most unused at the reset first), fast, tight, unknown. A window shorter than a day is listed only when it is fast or tight.
- *What used it*: the five sessions, tasks and agent types with the highest cost in the window of a limit, for the models of that limit only, with their share of that cost. There is no plan percent per session: in real data 1% of a plan was worth amounts of API cost that differ by a factor of four between windows, so such a figure would look exact and be wrong.
- *Notifications* (`plan_notifications = yes`, off by default, macOS only): after a sync, the dashboard server shows one for each limit that is fast, tight or expiring, once per limit, window and state. The table `meta` remembers what was shown. `notifier.py` sends it through `agentledger.app` in the data folder, because macOS opens the sender on a click and `osascript` sends as Script Editor. The app is an AppleScript that `osacompile` makes on this Mac at the first notification, and again when its script or the port changes. Started with a title and a text it shows them; started with nothing, as a click does, it opens the page. The texts are arguments of the app, never a part of its script. A limit that is tight only because another one is gives none. A fast pace and 90% are two warnings. The use is as new as the last reading, so a limit that fills faster than its reading interval is reported late.

## 9. Privacy and security

- Everything stays on the user's machines. No telemetry, no network call except the user's own `ssh` and, only when `claude_plan_minutes` or `antigravity_plan_minutes` is set, the usage request of that tool.
- The store holds token counts, ids, paths, titles and (unless `store_text = no`) a 200-character preview of each human prompt. Previews, titles, labels, command names, error texts and definition values pass a mask for common secret shapes: private key blocks, API keys and tokens with a known prefix, JWTs, `Bearer` and `Basic` values, a password in a URL, a value after a label such as `password=`, `token:`, `passphrase=`, `private_key:`, `DB_PASS=` or `credentials=` (also inside escaped JSON), a value after a flag such as `--password` or `--auth-token`, the password in `-u USER:PASSWORD`, and the value of a `Cookie` or `Set-Cookie` header. A preview is made from the first 2,000 characters of a prompt; the mask runs before the cut to 200, and a last word that the 2,000-character window cuts in two is dropped, so half a secret cannot pass. The mask is a filter for common shapes, not a guarantee: a secret with no known shape stays. `store_text = no` stores no prompt text at all.
- The server binds to 127.0.0.1, answers only requests whose `Host` is a loopback name, sends no CORS headers, and has no endpoint that changes data except `POST /api/sync`, which needs a custom request header that a cross-site form cannot send. It has no password: another user account on the same machine can read the page and can start a sync, so do not run it on a shared machine.
- The page runs one script and no other: the content policy (response header, and a `<meta>` tag for a saved page) names that script by its SHA-256 hash, the page has no handler in an attribute, and it never turns text into HTML. A link to a pull request shows the short label `#N` only for a pull request address on github.com; any other address shows its host name.
- A remote machine is trusted for its own records and no further. It can report any usage for itself, and by the rule of section 5.2 its copy of a record can take the place of another machine's copy. Its records cannot run code, reach a file, or stop the sync of another machine (section 7). So add only machines that you control.
- Files are private: the store with its side files, the lock file, the config file, the service file, exports and saved pages are written with mode 0600 (new folders 0700). An export goes to a new file that then takes the name, so it does not keep the wider mode of a file that was there and never writes through a link.
- In a CSV export, characters that are not printable become spaces, and a text cell that starts with `=`, `+`, `-` or `@` gets a `'` in front, so that a spreadsheet does not read it as a formula.
- Records from a remote are data: validated by type and range (a count from 0 to 10^10, a time from 0 to 10^11, any other number up to 10^15 in size), inserted with bound parameters, never evaluated. A record that fails is skipped and counted in the notes of the sync.
- `ssh` runs with an argument list, never through a shell.

## 10. Repository

```
pyproject.toml            no dependencies; console script
src/agentledger/
  collector.py            self-contained; also sent to remotes
  schema.sql  store.py  config.py  plan.py
  prices.py  prices.json  derive.py  sync.py
  reports.py  cli.py  server.py  page.html  service.py  notifier.py
tests/                    unittest; fixtures built by tests/make_fixtures.py
docs/DESIGN.md
```

- Tests use only generated transcripts. No real transcript, host name or path is ever committed.
- Required tests: every rule in sections 4 and 5.2, a second sync that changes nothing, a mirror plus its original, a `.zst` rollout, price matching and the long-context and fast rules, the turn rollup with a background agent.

## 11. Not in this version

- Credit balances and spend caps of a plan.
- Pull request outcome (merged, CI state, review rounds) through the user's own `gh`. It would be the tool's only network use, so it will be opt-in.
- A user rating per session or turn (`agentledger rate`), which would give a real outcome label.
- A menu bar item, a weekly digest, budgets, and notifications on systems other than macOS.
- An access token for the dashboard page.
- A background service on systems other than macOS.
- Other tools (Gemini CLI, OpenCode, Cursor agent): each needs one parser that emits the records of section 3.
- Project-level and plugin agent definitions in the routing check.
- Detection of test runs and commits inside a turn.

## 12. Known limits

- Transcript formats are not public contracts and change between releases. `doctor` reports lines it could not use.
- Advisor or other side-model usage inside one Claude response is priced as the main model.
- Codex cache-write tokens were zero in all sampled data; treating them as part of `input_tokens` is an assumption.
- Claude Code does not write every model call to the transcript. Calls that compact a conversation, helper calls on the main model and small-model side calls (titles, checks, page summaries) are missing. Claude Code's own cost record per session shows the size of this: in a check on about 290 sessions the stored cost was 1.4 percent below that record at the median, and about 8 percent below it in sessions with several compactions. `doctor` shows this ratio for the user's own data.
- That cost record is not a clean reference. It can include the cost of an earlier session that the session continued, and it is older than the last calls of a session that is still open.
- Fees per request, such as web search, are not priced. Only tokens are.
- The price table matched Claude Code's own cost figures to the cent for three models in that check. For other tools there is no such record to test against.
- Codex writes two running totals. The one inside its usage records agrees with the per-call numbers in every file that was checked. The one in its `token_count` events also counts other threads in some files and is not used.
- An agent type can have a definition in a project folder or a plugin. The routing check reads only the user-level files, so such a type shows as not defined.
- A plan limit is read as the limit of one account per tool. With two accounts, the newest reading of either one shows.
- Claude's plan percent includes use outside Claude Code, so it does not match the cost of the calls in the store.
- `claude_plan_minutes` needs a version of Claude Code whose `/usage` works in print mode. The answer must say that no model turn ran; if one ran, the next try is a day later.
- The routing check knows a definition only from the time the tool first read it. For the first row that is the change time of the file, which is also the last time any other key of that file changed. Earlier calls get no verdict.
- Antigravity writes no cache write count, no thinking count, no folder, no branch and no tool name. Its model names can have endings that are not an effort level; such a name is priced by its longest matching prefix, or shows as unpriced. A name with `-tiered` is never priced by the pattern of the model without it (section 6).
- A session in a detached checkout has no branch. It joins a branch's task only when its folder had exactly one branch (section 8.1); otherwise it is grouped by folder.
- The file filter uses ctime, so a change of a file's mode or owner makes the next sync read it again. That costs time and changes no row.
- The claim that the final state does not depend on the read order is tested for two machines. With three or more machines that hold copies of one record, the fields that the winning copy leaves empty can come from different copies in different orders. The winner and its token counts do not change.
- A new collector version reads every file again and stores what it finds by the rule of section 5.2: for a call, the copy with the larger token total wins. So a release that corrects a count upward corrects the stored rows, and a release that corrects one downward does not. Such a release must say that the store has to be built again (move the file away and sync).
- Between two reads of every file, the hub does not see a transcript that arrives with old file times in a folder that was moved in, and a transcript root that changed (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`). The next full read finds them. With `full_read_days = 0` only `sync --full` does.
- The Codex fallback for a file without usage records (section 4.2) has three limits that were left as they are, because the formats that they need were not found: in 1,727 rollout files of two machines every file with usage had usage records, each record was written before its `token_count` event (88,000 pairs), and no fork was without ordinals. (1) A call that the fallback stored is not removed when a later read of the same file finds usage records, so a file that is read in the seconds between an early `token_count` event and its first record keeps one call too many. (2) A fallback file with more than one `turn_context` and no `task_started` event gives its calls one turn id and no prompt. (3) A fork of a fallback file that has no ordinals counts the copied history again.
- A record that only a mirror folder holds takes the name of the machine that the folder belongs to (section 5.2). The store learns that from records that a mirror and a machine both hold, while it reads. When two remote machines both hold originals of records from one mirror folder, the machine that is read first gets the folder, so the name of the mirror-only rows can depend on the read order. Costs and counts do not change.
- A machine is known by its name. A new `local_name`, or a new name of a remote in the config, starts a new machine: the stored rows keep the old name and the next sync reads every file under the new one, without counting a call twice. Without `local_name` the name is the computer name (macOS) or the host name, so set `local_name` to keep it fixed.
- The Antigravity parser holds one conversation log in memory while it reads it. The largest log measured was 3.4 MB.
- A call without a time is in no report of a range. `doctor` counts such calls. None was found in real data.
- A call that was never synced before its transcript was deleted is lost. Sync at least as often as the tools delete transcripts (Claude Code: 30 days by default).

## 13. Module interfaces

All files are under `src/agentledger/`. Times are UTC epoch seconds.

```
collector.py   self-contained: standard library only, imports nothing from this package, Python 3.8+
    SCHEMA = 1
    VERSION = "0.4.1"
    collect(since=0.0, home=None, tools=("claude", "codex", "antigravity"), store_text=True) -> iterator of record dicts
        Yields `hello` first and `bye` last. `home` replaces the user's home folder (tests).
        With home=None the variables CLAUDE_CONFIG_DIR and CODEX_HOME are honored.
    main(argv=None) -> int
        Flags: --since FLOAT, --home PATH, --tools LIST, --no-text. One JSON object per line on stdout.

config.py      paths(), load(), add_machine(), remove_machine(), check_machine()      (see the file)
               default_name() -> str        the machine name when the config gives none
               Config fields: local_name, store_text, auto_sync_minutes, full_read_days,
               claude_plan_minutes, antigravity_plan_minutes, plan_notifications, machines, prices
               set_price(prefix, values, config_file=None) -> None      write or replace one [price:PREFIX] section
               check_price_value(key, value) -> None        raise ValueError unless the number can be that price key
               remove_price(prefix, config_file=None) -> bool

store.py       connect(db_file=None) -> sqlite3.Connection
                   A complete store is opened without a write. An older one is upgraded in place, in one transaction (5.1). One of a newer version is refused and not changed.
               is_demo(conn) -> bool        True for a store with invented data, which is never synced
               ingest(conn, machine, records) -> IngestResult
                   Applies section 5.2 in one transaction. `records` is an iterable of dicts as collect()
                   yields them. With no `bye` record: roll back and return complete=False.
                   IngestResult fields: complete, hello, bye, counts (kind -> int), warnings (list of str)
               forget_text(conn) -> int     remove every stored prompt preview; the number that were there

prices.py      load_prices(conn, overrides=None) -> None
                   Fill table `prices` from prices.json plus config overrides; keep a hash in `meta`.
               check(overrides) -> None     raise ValueError when load_prices could not use them; needs no store
               price_for(conn, model) -> sqlite3.Row or None       the longest pattern that fits (section 6)
               FITS_SQL, MATCH_SQL          the same rule as SQL text, for derive, reports and the command line
               cost(price, in_tok, cr_tok, cw_tok, cw1h_tok, out_tok, speed) -> float

derive.py      derive(conn) -> None        section 5.3 plus calls.cost; idempotent

sync.py        sync(conn, cfg, only=None, days=None, full=False, progress=None, home=None) -> list of SyncResult
                   Collects every machine (the local one and cfg.machines) in parallel, ingests each in its
                   own transaction, then runs load_prices and derive once.
                   Raises ValueError before anything is read: unknown machine, unusable price, demo store.
                   SyncResult fields: machine, ok, status, records, seconds, notes (list of str, section 7)
               check_machine(cfg, name) -> (reachable, detail)
               stale_machines(conn, cfg, max_age_s) -> list of names whose last try is older, or that had none
               unfinished(conn) -> bool     a sync stored records and did not get to their costs and turns
               mark_unfinished(conn, value) -> None     set or clear that note (a price change sets it too)
               lock(conn)                   context manager: the advisory lock of a sync; yields False when busy

reports.py     one function per report:  f(conn, start, end, machine=None, tool=None, **options) -> dict
               REPORTS: dict of name -> function (includes `tasks` and `routing`)
               dashboard(conn, days=7, machine=None, tool=None, now=None) -> dict with every section the page shows
                   (includes `tasks` and `routing`)
               All results are JSON-serializable. One connection runs one report at a time.

cli.py         main(argv=None) -> int          `python -m agentledger` runs it too
               end_on_signals() -> None        SIGTERM and SIGHUP end the program through its exit functions;
                                               main() calls it only when it runs as the program

service.py     LABEL = "agentledger.dashboard"
               plist(program_args, log_file, environment) -> bytes     the launchd agent file
               install(port=8377, *, agents_dir=None, run=subprocess.run) -> Path
                   Write the file (mode 0600) and load it. Raises ServiceError on a system that is not macOS,
                   when the port is in use, or when launchd refuses the file (the file is then removed).
               remove(*, agents_dir=None, run=subprocess.run) -> bool
               status(*, agents_dir=None, run=subprocess.run) -> dict
               `agents_dir` and `run` exist for tests: no test runs launchctl.

notifier.py    show(title, words, page) -> bool     a macOS notification that opens `page` on a click

server.py      render_page(data, live=False) -> str        the page with `data` embedded
               render(data, live=False) -> (page, script source)       the same, with the policy source of its script
               script_source(page) -> str      `'sha256-...'` for the one script of the page; ValueError otherwise
               make_server(port=8377, db_file=None, cfg=None, sync_fn=None, timer=True) -> ThreadingHTTPServer
               serve(port=8377, open_browser=True) -> None
```

The local machine is stored in `machines` under `cfg.local_name` with kind `local`.
