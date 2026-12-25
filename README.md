# agentledger

A local usage and cost monitor for AI coding agents. It reads the transcripts that Claude Code, Codex CLI and
Antigravity already write, on one or more machines, and shows what you spent, on what, and what lost caches
cost.

It answers these questions, most important first:

1. What did I spend, on which machine, tool, model and effort level?
2. Is my routing working: does the model and effort that I defined do the work?
3. Where can I save (cache rebuilds, oversized contexts, expensive turns)?
4. What did each model and effort level produce, and what do features cost (subagents, workflows, skills, slash
   commands, effort modes)?

Everything stays on your machines. There is no telemetry and no call to any provider API. The only network use
is your own `ssh` to the machines you add. Two settings, off by default, also let Claude Code and Antigravity ask
for your plan use (see [Plan limits](#plan-limits)).

![The dashboard with invented demo data](docs/dashboard.png)

## Requirements

- Python 3.9 or later and SQLite 3.37 or later on the machine where you look at the numbers (the hub).
- macOS or Linux.
- No third-party packages.
- A remote machine needs only `ssh` access with a key and `python3` (3.8 or later). Nothing is installed or
  written there.

## Install

```bash
uv tool install git+https://github.com/DerekW00/agentledger
```

From a clone of this repository, `uv tool install .`, `pipx install .` and `pip install .` work too.

## Quick start

```bash
agentledger
```

The first run reads all transcripts on this machine. This can take some minutes. Later runs read only the files
that changed, and once a day every file again (see [Sync](#sync)). The output is a summary for today, yesterday,
the last 7 days and the last 30 days.

```bash
agentledger serve
```

This opens the dashboard at `http://127.0.0.1:8377`. While it runs, it reads the local transcripts every 10
minutes. The address of the page keeps the range, machine and tool that you chose, so a bookmark or a reload
opens the same view.

On macOS you can keep the dashboard running after login:

```bash
agentledger service install
```

The command prints the one file that it writes (a launchd agent under `~/Library/LaunchAgents`).
`agentledger service remove` stops the server and deletes that file. The server runs with the values that
`AGENTLEDGER_HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `CLAUDE_CONFIG_DIR` and `CODEX_HOME` had when you ran
`service install`.

## More than one machine

Pick one machine as the hub (usually your laptop) and add the others:

```bash
agentledger machines add buildbox alex@buildbox
```

The second argument is an `ssh` target: a host, `user@host`, or an alias from your `~/.ssh/config`. Every sync
then also runs the collector on that machine through `ssh`, with the collector source sent on stdin. If a
machine cannot be reached, the report says so and shows the age of its data.

No timer ever uses `ssh`. The dashboard server reads only local files on its own. A remote machine is read when
you run a command, when you open or reload the dashboard, and when you press its Sync button. The reason: an
`ssh` key can sit behind a password manager that asks for approval, and such a prompt must appear only while you
are there.

The Claude desktop app keeps copies of remote sessions on the local machine. agentledger reads these copies
too, counts every model call once, and prefers the original when it can read it.

## Sync

A sync reads the transcript files that changed since the last sync of that machine. A report command syncs first
each machine whose last try is older than `auto_sync_minutes`; `--no-sync` skips that.

The change time of a file does not show every transcript that arrives. A folder that is moved in keeps the times
of its files, and a folder that could not be read can become readable. So once a day (`full_read_days`) a sync
reads every file of a machine again. `agentledger sync --full` does that at once. A full read changes no row
that is already right.

A sync that is complete says what it could not read, under the name of the machine:

```
buildbox: ok, 1,204 records, 3.1s
  2 files not read: no zstd
  folder not read: /home/alex/.claude/projects/old (PermissionError)
```

`no zstd` means that a compressed Codex file needs Python 3.14, the `zstandard` module or the `zstd` program on
that machine. A folder that is a symbolic link is named and not followed. A transcript that is a symbolic link,
and anything else that is not a regular file, is counted as `not a regular file` and not opened.
`agentledger doctor` and the dashboard show these lines until a read of every file no longer finds the problem.
The figures do not have what these files hold.

`agentledger sync --days N` limits a first read, and a read with `--full`, to the files of the last N days. On
any other sync it cannot hide what is new: a sync always reads from where the last one stopped.

When you give a remote machine another `ssh` target, the next sync reads every file of the new target. The rows
of the old target stay in the store under the same name.

## Commands

| Command | Shows |
|---|---|
| `agentledger` | Summary: plan limits; today, yesterday, 7 days, 30 days; data age per machine |
| `agentledger plan` | Plan limits: percent used, time passed, pace, reset time; past windows |
| `agentledger summary` | Totals by day, machine, tool, model, role and effort |
| `agentledger models` | Model and effort: calls, cost, context size, cache hit rate, turn outcomes |
| `agentledger turns` | The most expensive turns, with outcome signals |
| `agentledger sessions` | Sessions by cost |
| `agentledger session ID` | One session, turn by turn |
| `agentledger tasks` | Sessions grouped by machine, folder and git branch, with pull request links |
| `agentledger routing` | Defined against actual model and effort: agent types, and main sessions per day |
| `agentledger agents` | Subagents: type, requested and actual model and effort, cost, first request size; workflow runs |
| `agentledger features` | Workflows, keyword opt-ins, skills, slash commands, effort levels, entry points |
| `agentledger efficiency` | Cost by token class, cache rebuilds by cause, context sizes |
| `agentledger doctor` | Data health: machines, skipped files, models with no price, cost cross-check |
| `agentledger prices` | The price table in use |
| `agentledger prices set PREFIX --input N --output N --cache-read N --cache-write N` | Add or change a price (USD per million tokens); `prices unset PREFIX` removes it |
| `agentledger export calls` | CSV or JSON |
| `agentledger sync` | Read new transcript data now |
| `agentledger machines list` | Configured machines |
| `agentledger serve` | The dashboard, served on this machine only |
| `agentledger html` | The dashboard as one file |
| `agentledger service install` | Keep the dashboard server running after login (macOS); also `status` and `remove` |

Report commands take `--days N` (default 7) or `--since DATE --until DATE`, `--machine NAME`, `--tool claude` or
`--tool codex` or `--tool antigravity`, and `--json`. They sync first (see [Sync](#sync)); `--no-sync` skips
that.

## What the numbers mean

**Cost** is the API list price of the tokens, from a dated price table in this repository
(`src/agentledger/prices.json`). On a subscription plan it is an equivalent, not a bill. A model with no entry in
the table has no cost: its calls are counted and shown as unpriced, never guessed. `agentledger doctor` names
such models, and `agentledger prices set` gives one a price. The tool never fetches prices. A cost that is not
known is not zero: a median or an average covers only the turns or agent runs whose calls all have a price, and
the report says how many it left out.

**A turn** is one prompt that you typed, plus everything it caused: the model calls of the main thread, every
subagent and workflow it started (also when they finish later), and continuations that a background result
triggered.

**Outcome columns** (interrupted, tool errors, maybe corrected, pull request linked, duration) are signals that
the transcripts happen to hold. They are not quality scores. Harder work usually goes to the larger model, so a
comparison between models shows what happened, not what caused it. "Maybe corrected" means that your next prompt
started with words such as "no", "wrong" or "undo", at most 30 minutes after the last answer that you had seen.

**An agent run** is one subagent from its start to its last call. It counts once, for the model and effort that
cost most in it. A run with calls on more than one model is marked as mixed; each call still counts for its own
model in the sums per model.

**A task** is the set of sessions on one machine that share a working folder and a git branch. A session counts
for the folder and branch that most of its lines carry. Sessions on `main`, `master` or no branch are grouped by
folder only. One exception: a folder that only ever had one branch is a worktree of that branch, so its sessions
with no branch (a detached `HEAD`) belong to that branch's task.

**The routing check** compares what ran with what you defined. The collector reads the `model` and `effort`
lines of your agent definition files (`~/.claude/agents/*.md`, `~/.codex/agents/*.toml`) and the default model
and effort in `~/.claude/settings.json` and `~/.codex/config.toml`, on each machine. It reads those keys and
nothing else from these files. For each agent run the report says whether it ran as defined, ran as the call
asked (an override), or ran as neither. For main sessions it shows how much of the cost ran on the default model
and how much on another one. The store keeps the history of the definitions, so a past day is checked against
the definition of that day.

**A rebuild** is a call in the middle of a thread that could not reuse the prompt cache for most of its
context. The report gives the cause it can see: a compaction, a model change, or an idle gap longer than the
cache lifetime. New text in the call does not count. A compaction is in the list and not in the sum, because the
shorter context makes later calls cheaper.

## Plan limits

`agentledger plan` and the Plan section of the dashboard show how much of each subscription limit is used, when it
resets, and where the use ends at the reset if the pace stays the same. They also list past windows with the
highest percent that was read.

- **Codex** writes its limits into every transcript, so nothing has to be set, and past weeks are there from the
  first sync.
- **Claude Code** writes no limit into its transcripts. It keeps its last reading in `~/.claude.json`, and renews it
  only when somebody opens `/usage`. The collector takes that reading (and no other key of the file). To keep it
  fresh, set `claude_plan_minutes = 30`: a sync of this machine then runs Claude Code's own `/usage` command at most
  every 30 minutes. That is a request from Claude Code to Anthropic. It uses no model and no tokens. It is off by
  default. Past windows start when the readings start.
- **Antigravity** keeps no limit on disk. Set `antigravity_plan_minutes = 30`: a sync of this machine then runs
  `agy usage` at most every 30 minutes, and stores its answer. That is a request from Antigravity to Google, with no
  model call. It is off by default. The limits are per group of models, weekly and 5 hours.

At the top of the page and of `agentledger`, a short list says what to use now:

- **Resets soon**: 30% or more is left and the reset is less than 24 hours away. What is left is lost at the reset.
- **OK**: no warning.
- **Fast pace**: 50% or more is used, and an even pace, day and night, uses up the rest before the reset.
- **Tight**: 90% or more is used.
- **Not known**: there is no reading of this window, or the last one is old and there were calls after it.

"What used it" on each limit lists the sessions, tasks and agent types that cost most in that window. With
`plan_notifications = yes` the dashboard server shows a macOS notification when a limit gets a fast pace, becomes
tight or resets soon, once each per window. A click on it opens
the dashboard. The first one makes a small app, `agentledger.app`, next to the store, and macOS asks once if
"agentledger" may send notifications: allow it. It is off by default.

A limit belongs to an account, so the readings of all machines go together: use one account per tool. The percent is
the provider's own figure. It also counts use that is in no transcript, such as chat in the Claude app, so it can
rise while the cost in the store does not.

## Configuration

The config file is `~/.config/agentledger/config.ini`. The store is `~/.local/share/agentledger/ledger.db`.
`XDG_CONFIG_HOME` and `XDG_DATA_HOME` move them; `AGENTLEDGER_HOME` puts both in one folder.

```ini
[agentledger]
local_name = laptop
store_text = yes
auto_sync_minutes = 10
full_read_days = 1
claude_plan_minutes = 0
antigravity_plan_minutes = 0
plan_notifications = no

[machine:buildbox]
ssh = alex@buildbox

[price:some-model-prefix]
input = 1.0
output = 5.0
cache_read = 0.1
cache_write = 1.25
```

`local_name` is the name of this machine in the store. Without it the name is the computer name (macOS) or the
host name. Set it: a machine with a new name is a new machine in the reports. `full_read_days = 0` turns the
daily read of every file off. `claude_plan_minutes` and `antigravity_plan_minutes` are how often these
tools are asked for a new plan reading; `0` is never (see [Plan limits](#plan-limits)).

`store_text = no` takes effect at the next sync: the collector then sends no prompt text, and the sync erases
the previews that are already in the store, also from the unused parts of the file. Backups of the file keep them.

A `[price:...]` section changes or adds one row of the price table. Prices are in USD per million tokens. The
longest prefix that matches a model id wins. A new prefix needs `input` and `output`. A cache rate that you leave
out is the input rate: no discount is taken for granted. A model id with `-tiered` in it is sold on another price
list, so it never takes the price of the model without that part: it shows as a model with no price until you
set one (`agentledger prices set gemini-4-hydrogen-tiered --input N --output N --cache-read N --cache-write N`).

## Privacy

- The store holds token counts, model names, ids, folder paths, session titles, and the first 200 characters of
  each prompt you typed. Set `store_text = no` to keep prompt text out.
- Prompt previews, titles and labels pass a mask for common secret shapes before they leave the machine they
  were read on: keys and tokens with a known prefix, private key blocks, `Bearer` and `Basic` values, a password
  in a URL or after `-u user:`, cookie headers, and a value after a label or a flag such as `password=`,
  `DB_PASS=` or `--token`. The mask is a filter, not a guarantee. A secret with no known shape stays in the
  preview.
- The store, the config file, exports and saved pages are readable by your user only.
- The dashboard server listens on `127.0.0.1` only and answers only requests addressed to that address. It has
  no password. Another account on the same machine can open the page and start a sync, so do not run it on a
  shared machine.
- Add only machines that you control. A remote machine cannot run code on the hub or reach its files, but it
  decides what its own records say, and its copy of a record can replace the copy of another machine.
- `ssh` runs without agent, X11 or port forwarding, whatever your `ssh` config says for the host.
- A page of another site cannot start a sync, and a visit that another site started does not start one by
  itself.
- A CSV export puts a `'` before a text cell that starts with `=`, `+`, `-` or `@`, so that a spreadsheet does
  not read it as a formula.
- From settings files the collector takes the model and effort keys only, and from `~/.claude.json` the plan usage
  only.

## How it works

```
 hub                                     remote machines
 ┌──────────────────────────────┐        ┌──────────────────────────┐
 │ cli ── sync ── collector ────┼─ ssh ──┼─▶ python3 - (collector)   │
 │          │        (local)    │◀ JSONL ┼── reads transcripts only  │
 │          ▼                   │        └──────────────────────────┘
 │   SQLite store ── reports ── terminal tables
 │          └──────── server ── dashboard page
 └──────────────────────────────┘
```

The collector is one self-contained Python file. It turns transcript lines into six kinds of records: model
calls, prompts, threads, agent spawns, workflow runs and events, plus the model and effort definitions. The hub
stores each record once, by the id that the provider gave it, whatever number of files or machines it was found
in. Rows stay in the store after the tools delete old transcripts. [docs/DESIGN.md](docs/DESIGN.md) has the
record contract, the parsing rules and the accounting rules.

## Limits

- Transcript formats are not public contracts. They change between releases of the tools. `agentledger doctor`
  reports lines and files it could not use, and the overview warns when changed transcripts give no usable calls.
- Claude Code does not write every model call to the transcript: calls that compact a conversation and small
  helper calls are missing. Claude Code keeps its own cost figure per session; `agentledger doctor` shows how the
  stored cost compares with it. On the author's data the stored cost was 1.4 percent lower at the median, and
  about 8 percent lower in sessions with several compactions.
- Fees that are not tokens (for example web search requests) are not priced.
- Antigravity transcripts have no cache write count, no thinking count, no folder and no branch. Its sessions
  are one task per machine. A subagent that an Antigravity session starts is an agent run of that session; the
  model that the session asked for is an alias of the tool (`pro`, `flash`), not a model id.
- The routing check reads user-level definition files only. An agent type that a project folder or a plugin
  defines shows as not defined.
- The routing check knows a definition from the time agentledger first read it (for the first read: from the
  time the file last changed). Calls before that time get no verdict.
- A model name with an ending that the price table does not list is priced by its longest matching prefix. The
  one exception is a name with `-tiered` (see Configuration).
- A call that was never synced before its transcript was deleted is lost. Claude Code deletes transcripts after
  30 days by default, so sync at least that often.
- A machine is known by its name. After a change of `local_name`, or of the name of a remote, the stored rows
  keep the old name and new rows get the new one. No call is counted twice.
- A new version of agentledger reads every file again. It can correct a stored token count upward, not downward.
  The store itself is upgraded in place and keeps its history. An older version cannot open it after that.
- Credit balances and spend caps are not read.

## Development

```bash
python3 -m unittest discover -s tests -v
```

All test data is invented and generated by the tests. Do not add a real transcript, host name or path to this
repository.

```bash
python3 tests/demo_store.py /tmp/agentledger-demo
```

```bash
AGENTLEDGER_HOME=/tmp/agentledger-demo agentledger serve
```

These two commands show the dashboard on an invented data set. A store with demo data is never synced, so your
own transcripts do not mix with it.

## License

MIT. See [LICENSE](LICENSE).
