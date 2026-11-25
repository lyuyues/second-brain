#!/usr/bin/env python3
"""
init_db.py — create the brain.db SQLite schema

Moves Second Brain from "localStorage + JSON files" to "the DB is the system of record".

The DB is the asset; the UI is replaceable.

Run: python3 init_db.py
- Idempotent (safe to re-run)
- Never deletes data (existing tables are not recreated)
- To reset: python3 init_db.py --reset
"""
import argparse
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "brain.db"

SCHEMA = """
-- ──────────────────── Nodes (unified model) ────────────────────
-- Every "thing" goes into the nodes table; type distinguishes: source / concept / project / question / highlight
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK(type IN ('source','concept','project','question','highlight','comment')),
  subtype TEXT,                       -- source: 'book' / 'paper'
  label TEXT NOT NULL,
  detail TEXT,
  -- Metadata (nullable)
  author TEXT,
  year INTEGER,
  doi TEXT,
  venue TEXT,
  page INTEGER,                       -- for highlights
  weight INTEGER,                     -- concept importance
  highlights_count INTEGER,           -- total highlights of a source
  reader_comment TEXT,                   -- highlight: the annotation the reader wrote at the time
  source_id TEXT,                     -- source a highlight belongs to
  zotero_tags TEXT,                   -- JSON array, tags a source inherits from Zotero
  is_data_confirmed INTEGER DEFAULT 0,-- confirmed by the data itself (projects + user-annotated highlights)
  is_ai_generated INTEGER DEFAULT 1,  -- proposed by AI vs. present in the data
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(source_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_source ON nodes(source_id);

-- ──────────────────── Edges (relations) ────────────────────
CREATE TABLE IF NOT EXISTS edges (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_node_id TEXT NOT NULL,
  target_node_id TEXT NOT NULL,
  edge_type TEXT NOT NULL,            -- cites / instantiates / relates_to / echoes / contradicts / extends / answers
  label TEXT,
  is_data_confirmed INTEGER DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(source_node_id, target_node_id, edge_type),
  FOREIGN KEY(source_node_id) REFERENCES nodes(id),
  FOREIGN KEY(target_node_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_node_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_node_id);
CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(edge_type);

-- ──────────────────── All highlights (even those not in the graph) ────────────────────
-- nodes.highlight only stores the ones in the graph; this table stores every highlight in Zotero
CREATE TABLE IF NOT EXISTS highlights_full (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id TEXT NOT NULL,
  page INTEGER,
  text TEXT NOT NULL,
  color TEXT,
  reader_comment TEXT,
  annotation_type TEXT,               -- highlight / underline / note / image / ink
  image_path TEXT,                    -- relative path under screenshots/ for image annotations
  is_standalone_note INTEGER DEFAULT 0,
  zotero_key TEXT,
  highlighted_at TEXT,
  FOREIGN KEY(source_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_hl_source ON highlights_full(source_id);

-- ──────────────────── Themes (lens) ────────────────────
CREATE TABLE IF NOT EXISTS domains (
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  color TEXT
);
CREATE TABLE IF NOT EXISTS node_domains (
  node_id TEXT NOT NULL,
  domain_id TEXT NOT NULL,
  PRIMARY KEY (node_id, domain_id),
  FOREIGN KEY(node_id) REFERENCES nodes(id),
  FOREIGN KEY(domain_id) REFERENCES domains(id)
);

-- ══════════════════════ User-input layer (core) ══════════════════════
-- These tables hold what the user has actually built in their head

CREATE TABLE IF NOT EXISTS node_confirmations (
  node_id TEXT PRIMARY KEY,
  status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(node_id) REFERENCES nodes(id)
);

CREATE TABLE IF NOT EXISTS edge_confirmations (
  edge_id INTEGER PRIMARY KEY,
  status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(edge_id) REFERENCES edges(id)
);

CREATE TABLE IF NOT EXISTS node_notes (
  node_id TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(node_id) REFERENCES nodes(id)
);

CREATE TABLE IF NOT EXISTS node_renames (
  node_id TEXT PRIMARY KEY,
  custom_label TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(node_id) REFERENCES nodes(id)
);

CREATE TABLE IF NOT EXISTS answers (
  question_id TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(question_id) REFERENCES nodes(id)
);

-- ──────────────────── Audit log (undo / history) ────────────────────
CREATE TABLE IF NOT EXISTS actions_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  action TEXT NOT NULL,               -- confirm / reject / note_save / rename / answer_save / pending / clear_all
  target_type TEXT NOT NULL,          -- node / edge / question
  target_id TEXT NOT NULL,
  before_state TEXT,                  -- JSON snapshot
  after_state TEXT
);
CREATE INDEX IF NOT EXISTS idx_log_ts ON actions_log(ts);
CREATE INDEX IF NOT EXISTS idx_log_target ON actions_log(target_type, target_id);

-- ──────────────────── Agent chat history ────────────────────
CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  node_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user','assistant')),
  content TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (node_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_agent_msg_node ON agent_messages(node_id, id);

-- ──────────────────── meta (key-value store for wiring/version etc.) ────────────────────
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Delete the DB and rebuild it (destructive!)")
    args = parser.parse_args()

    if args.reset:
        if DB_PATH.exists():
            confirm = input(f"⚠️  Really delete {DB_PATH}? All user input will be lost. [y/N]: ").strip().lower()
            if confirm == 'y':
                DB_PATH.unlink()
                print(f"🗑  Deleted {DB_PATH}")
            else:
                print("aborted.")
                sys.exit(0)

    conn = sqlite3.connect(str(DB_PATH))
    # Foreign key enforcement
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)

    # set schema version
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '1')"
    )
    conn.commit()

    # Report
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print(f"✓ {DB_PATH}")
    print(f"  tables: {', '.join(t[0] for t in tables)}")
    conn.close()


if __name__ == "__main__":
    main()
