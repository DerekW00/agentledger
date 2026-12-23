-- agentledger store, schema 1. See docs/DESIGN.md sections 3 and 5.
--
-- Record tables (calls, prompts, threads, spawns, runs, events, limits) have primary key (tool, id).
-- machine, mirror and src_ts describe the source copy that won (DESIGN 5.2):
--   machine  name of the machine the record belongs to, or 'mirror:<folder>' for an unmatched mirror
--   mirror   '<reporting machine>:<mirror folder>' when the winning copy came from a mirror folder, else NULL
--   src_ts   first timestamp found in the source file (epoch seconds)
-- Columns under "derived" are filled by derive.derive() after each sync and are NULL until then.
-- All timestamps are UTC epoch seconds.

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS machines (
  name        TEXT PRIMARY KEY,
  kind        TEXT NOT NULL,            -- 'local' or 'ssh'
  target      TEXT,                     -- ssh target; NULL for local
  last_try_at REAL,
  last_ok_at  REAL,
  last_status TEXT,                     -- 'ok' or a short error text
  remote_now  REAL,                     -- that machine's own clock at its last complete sync
  collector   TEXT,                     -- collector version of the last complete sync
  py          TEXT,
  last_full_at REAL,                    -- hub time of the last complete sync that read every file
  notes       TEXT                      -- JSON list: what the last complete sync could not read
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS files (
  machine   TEXT NOT NULL,
  path      TEXT NOT NULL,
  tool      TEXT NOT NULL,
  size      INTEGER,
  mtime     REAL,
  lines     INTEGER,
  bad_lines INTEGER,
  skipped   TEXT,                       -- reason when the file was not read
  seen_at   REAL,
  PRIMARY KEY (machine, path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS mirror_alias (
  mirror  TEXT PRIMARY KEY,             -- '<reporting machine>:<mirror folder>'
  machine TEXT NOT NULL                 -- machine that holds the originals
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS prices (
  pattern        TEXT PRIMARY KEY,      -- model id prefix; the longest matching prefix wins
  input          REAL NOT NULL,         -- USD per million tokens
  output         REAL NOT NULL,
  cache_read     REAL NOT NULL,
  cache_write    REAL NOT NULL,
  cache_write_1h REAL,                  -- NULL: use cache_write
  long_over      INTEGER,               -- context size above which the long-context rule applies; NULL: none
  long_in_mult   REAL,
  long_out_mult  REAL,
  fast_mult      REAL,                  -- NULL: no fast-mode price known
  source         TEXT,
  as_of          TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS calls (
  tool      TEXT NOT NULL,
  id        TEXT NOT NULL,
  thread    TEXT,
  prompt    TEXT,
  ts        REAL,
  model     TEXT,
  req_model TEXT,
  effort    TEXT,
  in_tok    INTEGER NOT NULL DEFAULT 0, -- contract key "in"
  cr_tok    INTEGER NOT NULL DEFAULT 0, -- "cr"
  cw_tok    INTEGER NOT NULL DEFAULT 0, -- "cw"
  cw1h_tok  INTEGER NOT NULL DEFAULT 0, -- "cw1h"
  out_tok   INTEGER NOT NULL DEFAULT 0, -- "out"
  think_tok INTEGER NOT NULL DEFAULT 0, -- "think"
  speed     TEXT,
  stop      TEXT,
  tools     INTEGER,
  skill     TEXT,
  machine   TEXT NOT NULL,
  mirror    TEXT,
  src_ts    REAL,
  -- derived
  cost        REAL,                     -- USD at list price; NULL when the model has no price
  root_prompt TEXT,                     -- the human prompt this call belongs to
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS prompts (
  tool    TEXT NOT NULL,
  id      TEXT NOT NULL,
  thread  TEXT,
  ts      REAL,
  origin  TEXT,                         -- human | notification | peer | auto | task | unknown
  root    TEXT,                         -- as collected: another prompt this one continues, if any
  text    TEXT,
  chars   INTEGER,
  command TEXT,
  flags   TEXT NOT NULL DEFAULT '',     -- sorted, comma-separated; '' when none
  machine TEXT NOT NULL,
  mirror  TEXT,
  src_ts  REAL,
  -- derived
  root_prompt TEXT,
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS threads (
  tool          TEXT NOT NULL,
  id            TEXT NOT NULL,
  kind          TEXT,                   -- main | agent | workflow_agent | guardian
  parent        TEXT,
  spawn         TEXT,
  run           TEXT,
  agent_type    TEXT,
  label         TEXT,
  phase         TEXT,
  cwd           TEXT,
  branch        TEXT,
  entry         TEXT,
  version       TEXT,
  title         TEXT,
  first_ts      REAL,
  last_ts       REAL,
  reported_cost REAL,
  stub          INTEGER NOT NULL DEFAULT 0,
  machine       TEXT NOT NULL,
  mirror        TEXT,
  src_ts        REAL,
  -- derived
  root_thread TEXT,
  root_prompt TEXT,                     -- for agent threads: the human prompt that caused them
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS spawns (
  tool       TEXT NOT NULL,
  id         TEXT NOT NULL,
  thread     TEXT,
  call       TEXT,
  prompt     TEXT,
  ts         REAL,
  kind       TEXT,                      -- agent | workflow | codex_agent | antigravity_agent
  agent_type TEXT,
  req_model  TEXT,
  req_effort TEXT,
  background INTEGER,
  label      TEXT,
  run        TEXT,
  child      TEXT,
  status     TEXT,
  machine    TEXT NOT NULL,
  mirror     TEXT,
  src_ts     REAL,
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS runs (
  tool        TEXT NOT NULL,
  id          TEXT NOT NULL,
  thread      TEXT,
  name        TEXT,
  status      TEXT,
  agents      INTEGER,
  duration_ms REAL,
  start_ts    REAL,
  machine     TEXT NOT NULL,
  mirror      TEXT,
  src_ts      REAL,
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS events (
  tool    TEXT NOT NULL,
  id      TEXT NOT NULL,
  thread  TEXT,
  prompt  TEXT,
  ts      REAL,
  -- interrupt | tool_error | denial | api_error | compaction | pr_link | turn_end | skill
  type    TEXT,
  n       REAL,
  s       TEXT,
  machine TEXT NOT NULL,
  mirror  TEXT,
  src_ts  REAL,
  -- derived
  root_prompt TEXT,
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

-- Readings of plan limits (DESIGN 3.5). A limit belongs to an account, not to a machine.
CREATE TABLE IF NOT EXISTS limits (
  tool       TEXT NOT NULL,
  id         TEXT NOT NULL,
  name       TEXT,                      -- names one limit of the tool, for example 'weekly' or 'weekly, Fable'
  scope      TEXT,                      -- the model family that the limit is for; NULL: all models
  plan       TEXT,
  window_min INTEGER,                   -- length of the window
  used       REAL,                      -- percent
  resets_at  REAL,                      -- end of the window
  ts         REAL,                      -- when the tool got the reading
  machine    TEXT NOT NULL,
  mirror     TEXT,
  src_ts     REAL,
  PRIMARY KEY (tool, id)
) WITHOUT ROWID;

-- What the user has set, with history (DESIGN 3.4 and 5.1). Not merged across machines. A row is in force from
-- its mtime until the mtime of the next row of the same (machine, tool, id); a last row with current = 0 ends at
-- its last_seen.
CREATE TABLE IF NOT EXISTS definitions (
  machine    TEXT NOT NULL,
  tool       TEXT NOT NULL,
  id         TEXT NOT NULL,             -- '<scope>:<name>'
  first_seen REAL NOT NULL,             -- hub time of the first and the last ingest that reported this row
  last_seen  REAL NOT NULL,
  since      REAL NOT NULL,             -- in force from this time ...
  until      REAL,                      -- ... until this time; NULL while it is in force
  mtime      REAL NOT NULL,             -- change time of the file, as last reported
  scope      TEXT,                      -- agent | default
  name       TEXT,                      -- agent type, or 'main' for the default
  model      TEXT,                      -- as written; NULL when the file does not set it
  effort     TEXT,
  path       TEXT,
  current    INTEGER NOT NULL,          -- 1 when the machine's last complete run reported this row
  PRIMARY KEY (machine, tool, id, first_seen)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS calls_ts          ON calls (ts);
CREATE INDEX IF NOT EXISTS calls_thread_ts   ON calls (tool, thread, ts);
CREATE INDEX IF NOT EXISTS calls_prompt      ON calls (tool, prompt);
CREATE INDEX IF NOT EXISTS calls_root_prompt ON calls (tool, root_prompt);
CREATE INDEX IF NOT EXISTS prompts_thread_ts ON prompts (tool, thread, ts);
CREATE INDEX IF NOT EXISTS threads_parent    ON threads (tool, parent);
CREATE INDEX IF NOT EXISTS threads_spawn     ON threads (tool, spawn);
CREATE INDEX IF NOT EXISTS spawns_thread     ON spawns (tool, thread);
CREATE INDEX IF NOT EXISTS spawns_child      ON spawns (tool, child);
CREATE INDEX IF NOT EXISTS events_thread_ts  ON events (tool, thread, ts);
CREATE INDEX IF NOT EXISTS events_root       ON events (tool, root_prompt);
