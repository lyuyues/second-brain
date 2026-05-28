#!/usr/bin/env python3
"""
init_db.py — 创建 brain.db SQLite schema

把第二大脑从"localStorage + JSON 文件"升级到"DB 是 system of record"。

DB 是 asset，UI 可换。

运行: python3 init_db.py
- 幂等（重复跑安全）
- 不删数据（已存在的表不会被重建）
- 若要重置: python3 init_db.py --reset
"""
import argparse
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "brain.db"

SCHEMA = """
-- ──────────────────── 节点 (统一模型) ────────────────────
-- 所有"东西"都进 nodes 表，type 区分: source / concept / project / question / highlight
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY,
  type TEXT NOT NULL CHECK(type IN ('source','concept','project','question','highlight','comment')),
  subtype TEXT,                       -- source: 'book' / 'paper'
  label TEXT NOT NULL,
  detail TEXT,
  -- 元信息 (nullable)
  author TEXT,
  year INTEGER,
  doi TEXT,
  venue TEXT,
  page INTEGER,                       -- highlight 用
  weight INTEGER,                     -- concept 重要性
  highlights_count INTEGER,           -- source 高亮总数
  reader_comment TEXT,                   -- highlight: 用户当时写的批注
  source_id TEXT,                     -- highlight 所属 source
  zotero_tags TEXT,                   -- JSON array, source 从 Zotero 继承的标签
  is_data_confirmed INTEGER DEFAULT 0,-- 数据层认它就是确认的（projects + 用户批注高亮）
  is_ai_generated INTEGER DEFAULT 1,  -- AI 提的还是数据本来就有
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY(source_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS idx_nodes_source ON nodes(source_id);

-- ──────────────────── 边 (关系) ────────────────────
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

-- ──────────────────── 全量高亮 (即使不进图) ────────────────────
-- nodes.highlight 只存"进图的"; 这张存"你 Zotero 里所有的"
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

-- ──────────────────── 主题域 (lens) ────────────────────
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

-- ══════════════════════ 用户投入层 (核心) ══════════════════════
-- 这些表的内容是"她真正在脑子里建立的东西"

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

-- ──────────────────── 审计 log (撤销 / 回溯) ────────────────────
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

-- ──────────────────── Agent 对话历史 ────────────────────
CREATE TABLE IF NOT EXISTS agent_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  node_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('user','assistant')),
  content TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (node_id) REFERENCES nodes(id)
);
CREATE INDEX IF NOT EXISTS idx_agent_msg_node ON agent_messages(node_id, id);

-- ──────────────────── meta (key-value 存放 wiring/version 之类) ────────────────────
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="删掉 DB 重建（毁灭性！）")
    args = parser.parse_args()

    if args.reset:
        if DB_PATH.exists():
            confirm = input(f"⚠️  确定要删 {DB_PATH}？所有 用户投入会丢. [y/N]: ").strip().lower()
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
