"""SQLite state: scan cache, settings, jobs, runs and the swap journal."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- One row per media file seen by the scanner. Probe columns are refreshed when
-- size or mtime change; the user columns (excluded, queue_pos) survive rescans.
CREATE TABLE IF NOT EXISTS files (
  path        TEXT PRIMARY KEY,
  size        INTEGER NOT NULL,
  mtime       INTEGER NOT NULL,
  probed_at   REAL,
  ext         TEXT,
  video       TEXT,
  resolution  TEXT,
  hdr         TEXT,
  dv_profile  INTEGER,
  dv_compat   INTEGER,
  hdr10plus   INTEGER,
  audio       TEXT,
  subtitles   TEXT,
  flags       TEXT NOT NULL DEFAULT '[]',
  action      TEXT NOT NULL DEFAULT 'ok',   -- ok | remux | convert_p7 | report
  error       TEXT,
  excluded    INTEGER NOT NULL DEFAULT 0,
  queue_pos   INTEGER,
  fail_size   INTEGER,                      -- set when a conversion failed; cleared
  fail_mtime  INTEGER,                      --   automatically once the file changes
  fail_reason TEXT
);
CREATE INDEX IF NOT EXISTS files_action ON files(action);

CREATE TABLE IF NOT EXISTS runs (
  id          INTEGER PRIMARY KEY,
  started     REAL NOT NULL,
  ended       REAL,
  trigger     TEXT NOT NULL,                -- schedule | manual | cli
  dry_run     INTEGER NOT NULL DEFAULT 0,
  converted   INTEGER NOT NULL DEFAULT 0,
  failed      INTEGER NOT NULL DEFAULT 0,
  deferred    INTEGER NOT NULL DEFAULT 0,
  skipped     INTEGER NOT NULL DEFAULT 0,
  remaining   INTEGER,
  stop_reason TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
  id       INTEGER PRIMARY KEY,
  run_id   INTEGER REFERENCES runs(id),
  path     TEXT NOT NULL,
  started  REAL NOT NULL,
  ended    REAL,
  result   TEXT,                            -- converted | skipped | deferred | failed | dry_run
  message  TEXT,
  log_path TEXT
);
CREATE INDEX IF NOT EXISTS jobs_path ON jobs(path);

-- Swap journal. A row is written before anything on the share is touched and
-- advanced after each step, so an interrupted swap can be rolled back.
CREATE TABLE IF NOT EXISTS swaps (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER REFERENCES jobs(id),
  created      REAL NOT NULL,
  state        TEXT NOT NULL,               -- pending | copied | archived | placed | done
                                            -- | rolled_back | restored | expired
  original     TEXT NOT NULL,               -- path of the MKV in the library
  final        TEXT NOT NULL,               -- path of the MP4 in the library
  archive_path TEXT NOT NULL,               -- where the MKV was moved to
  archive_day  TEXT NOT NULL,               -- YYYY-MM-DD folder in the archive
  sidecars     TEXT NOT NULL DEFAULT '[]',  -- JSON list of sidecar paths in the library
  size         INTEGER,                     -- size of the original
  updated      REAL,
  note         TEXT
);
CREATE INDEX IF NOT EXISTS swaps_state ON swaps(state);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None,
                          check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


def now() -> float:
    return time.time()


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def loads(s, default=None):
    if s is None:
        return default
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default
