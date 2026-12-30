# Contributing

Thank you for contributing to `agentledger`.

## Running tests

```bash
python3 -m unittest discover -s tests -v
```

To inspect dashboard changes against invented data without touching your own transcripts:

```bash
python3 tests/demo_store.py /tmp/agentledger-demo
AGENTLEDGER_HOME=/tmp/agentledger-demo PYTHONPATH=src python3 -m agentledger serve
```

## Project rules

- **No third-party dependencies.** `pyproject.toml` keeps `dependencies = []`; everything uses the Python standard library.
- **`collector.py` stays self-contained.** It is sent to remote machines over `ssh` and run from stdin, so it must remain a single file valid on Python 3.8, import only the allowed standard-library modules listed in `tests/test_collector.py`, never reference `__file__`, and never write to disk.
- **Hub compatibility.** Other modules target Python 3.9 or later and SQLite 3.33 or later.
- **Non-destructive store upgrades.** When `src/agentledger/schema.sql` changes, increment `SCHEMA_VERSION` in `src/agentledger/store.py` and add an upgrade step to `_UPGRADES` that keeps every existing row (the tools delete old transcripts).
- **Never guess prices.** Built-in prices in `src/agentledger/prices.json` come from provider pricing pages; unknown models stay unpriced (`cost = NULL`).
- **Invented test data only.** Never commit real transcripts, hostnames, usernames, secrets or personal file paths to tests, fixtures, docs or commits.

See [docs/DESIGN.md](docs/DESIGN.md) for the record contract, parsing rules and accounting definitions.
