# Security

`agentledger` runs locally, makes no telemetry calls, and sends no data to any provider API unless you opt in to `claude_plan_minutes` or `antigravity_plan_minutes`.

## Reporting a vulnerability

Please report security issues through GitHub Private Vulnerability Reporting on this repository rather than opening a public issue. Do not attach real transcripts, credentials, hostnames or private paths.

## In scope

- Bypasses of the secret mask in `src/agentledger/collector.py` for the shapes documented in [docs/DESIGN.md](docs/DESIGN.md) section 9 (the mask is a filter for common shapes, not a guarantee against arbitrary secrets).
- Reads through symbolic links, FIFOs or devices under transcript folders.
- Cross-origin sync triggers, `Host`-header bypasses, CSP bypasses or HTML injection in `src/agentledger/server.py` and `src/agentledger/page.html`.
- Unvalidated or unbounded fields accepted from remote collector output in `src/agentledger/sync.py` or `src/agentledger/store.py`.
- Formula injection in CSV exports or terminal control-character injection in CLI output.

## Documented boundaries

- The dashboard server listens on `127.0.0.1` without an access token. Another user account on the same machine can read it and start a sync, so do not run it on a shared machine.
- Remote machines configured under `[machine:...]` are trusted for their own records; their copy of a record can replace another machine's copy by the merge rules in `docs/DESIGN.md` section 5.2. Add only machines that you control.
