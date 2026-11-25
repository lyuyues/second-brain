#!/usr/bin/env python3
"""
ingest.py — load corpus.json + brain.json into brain.db

Strategy:
- Full re-import (clear content tables, keep user-input tables)
- The user's confirmations / notes / renames / answers are never touched

Run: python3 ingest.py
"""
import json
import sqlite3
from pathlib import Path

BRAIN_DIR = Path(__file__).resolve().parent
DB_PATH = BRAIN_DIR / "brain.db"
CORPUS = BRAIN_DIR / "corpus.json"
BRAIN  = BRAIN_DIR / "brain.json"

# Tables that hold "content" (re-imported each run)
CONTENT_TABLES = ["edges", "node_domains", "highlights_full", "nodes", "domains"]
# Tables that hold "the user's effort" (never touched)
USER_TABLES = ["node_confirmations", "edge_confirmations", "node_notes", "node_renames", "answers", "actions_log"]


def reset_content(conn):
    """Wipe ONLY AI-generated content that hasn't been user-edited.
    Preserves: user-created nodes, edges, sources, highlights, AND
    AI-generated nodes whose detail/label/anything has been user-edited.
    """
    conn.execute("PRAGMA foreign_keys = OFF")

    # Find AI-generated nodes that have user edits (preserve them)
    edited_ai_ids = {r[0] for r in conn.execute("""
        SELECT DISTINCT target_id FROM actions_log
        WHERE action IN ('detail_edit', 'rename', 'subtype_change', 'type_change', 'domains_edit')
          AND target_type = 'node'
    """)}
    user_n = conn.execute("SELECT COUNT(*) FROM nodes WHERE is_ai_generated = 0").fetchone()[0]
    user_e = conn.execute("SELECT COUNT(*) FROM edges WHERE is_data_confirmed = 1").fetchone()[0]

    # Delete AI nodes EXCEPT those with edits
    if edited_ai_ids:
        placeholders = ','.join('?' * len(edited_ai_ids))
        conn.execute(
            f"DELETE FROM nodes WHERE is_ai_generated = 1 AND id NOT IN ({placeholders})",
            list(edited_ai_ids)
        )
    else:
        conn.execute("DELETE FROM nodes WHERE is_ai_generated = 1")
    print(f"   preserved: {user_n} user nodes, {user_e} user edges, {len(edited_ai_ids)} edited AI nodes")

    # Delete AI-generated edges; keep user-created edges (even if their endpoints are
    # AI nodes — those will be re-created by ingest with same IDs)
    conn.execute("DELETE FROM edges WHERE is_data_confirmed != 1")

    # Orphan cleanup (in case)
    conn.execute("DELETE FROM node_domains WHERE node_id NOT IN (SELECT id FROM nodes)")

    # Fully clear highlights_full — it is reloaded from Zotero each time and has no user edits;
    # otherwise inserts pile up as duplicates. (Earlier bug: +13,557 dups per run)
    conn.execute("DELETE FROM highlights_full")

    # Domains: keep as-is (semi-static, includes user-added like 'math')

    # DO NOT reset sqlite_sequence — preserve edge ID continuity for kept user edges

    conn.execute("PRAGMA foreign_keys = ON")
    print(f"   preserved: {user_n} user nodes, {user_e} user edges")


def ensure_columns(conn):
    """Idempotent ALTER TABLE / CREATE TABLE for schema evolution."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)").fetchall()}
    if 'zotero_tags' not in cols:
        conn.execute("ALTER TABLE nodes ADD COLUMN zotero_tags TEXT")
    # agent_messages table (added 2026-05-12)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS agent_messages (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          node_id TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('user','assistant')),
          content TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY (node_id) REFERENCES nodes(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_agent_msg_node ON agent_messages(node_id, id)")


def ingest_brain_json(conn, brain_data):
    """Load nodes + edges + domains from brain.json."""
    nodes = brain_data.get("nodes", [])
    links = brain_data.get("links", [])
    meta_domains = (brain_data.get("meta") or {}).get("domains", [])

    # Domains
    for d in meta_domains:
        conn.execute(
            "INSERT OR REPLACE INTO domains (id, label, color) VALUES (?, ?, ?)",
            (d["id"], d["label"], d.get("color")),
        )

    # Nodes — INSERT new, or UPDATE metadata-only for existing (preserves user-edited detail/label)
    for n in nodes:
        existing = conn.execute("SELECT 1 FROM nodes WHERE id=?", (n["id"],)).fetchone()
        if existing:
            # Update non-edited fields: author, year, doi, venue, highlights_count
            conn.execute("""
                UPDATE nodes
                SET author = COALESCE(?, author),
                    year = COALESCE(?, year),
                    doi = COALESCE(?, doi),
                    venue = COALESCE(?, venue),
                    highlights_count = COALESCE(?, highlights_count)
                WHERE id = ?
            """, (n.get("author"), n.get("year"), n.get("doi"), n.get("venue"),
                  n.get("highlights_count"), n["id"]))
            continue
        conn.execute("""
            INSERT INTO nodes (
                id, type, subtype, label, detail,
                author, year, doi, venue, page, weight, highlights_count,
                reader_comment, source_id, is_data_confirmed, is_ai_generated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            n["id"],
            n["type"],
            n.get("subtype"),
            n["label"],
            n.get("detail"),
            n.get("author"),
            n.get("year"),
            n.get("doi"),
            n.get("venue"),
            n.get("page"),
            n.get("weight"),
            n.get("highlights_count"),
            n.get("reader_comment"),
            None,  # source_id for highlights: parse from id structure or leave null
            1 if n.get("confirmed") is True else 0,
            0 if n["type"] == "project" else 1,
        ))

        # Domains per node
        for dom in (n.get("domains") or []):
            conn.execute(
                "INSERT OR IGNORE INTO node_domains (node_id, domain_id) VALUES (?, ?)",
                (n["id"], dom),
            )

    # Try to fill source_id for highlight nodes (id pattern: highlight:<srcslug>:p<n>-<i>)
    highlight_nodes = [n for n in nodes if n["type"] == "highlight"]
    for hn in highlight_nodes:
        # Heuristic: highlight ID contains the source slug
        m = hn["id"].split(":")
        if len(m) >= 2 and m[0] == "highlight":
            candidate = f"source:{m[1]}"
            row = conn.execute("SELECT id FROM nodes WHERE id = ?", (candidate,)).fetchone()
            if row:
                conn.execute("UPDATE nodes SET source_id = ? WHERE id = ?", (candidate, hn["id"]))

    # Edges
    for l in links:
        s = l["source"]; t = l["target"]
        if isinstance(s, dict): s = s["id"]
        if isinstance(t, dict): t = t["id"]
        # Skip edges referencing non-existent nodes
        sN = conn.execute("SELECT 1 FROM nodes WHERE id=?", (s,)).fetchone()
        tN = conn.execute("SELECT 1 FROM nodes WHERE id=?", (t,)).fetchone()
        if not (sN and tN):
            continue
        conn.execute("""
            INSERT OR IGNORE INTO edges (
                source_node_id, target_node_id, edge_type, label, is_data_confirmed
            ) VALUES (?, ?, ?, ?, ?)
        """, (s, t, l["type"], l.get("label"), 1 if l.get("confirmed") is True else 0))

    return len(nodes), len(links), len(meta_domains)


def ingest_corpus_json(conn, corpus_data):
    """Load full highlights + Zotero tags from corpus.json.

    Strategy:
    1. Try to match corpus source to existing brain.db node (3 progressive title lookups)
    2. If no match → AUTO-CREATE a new source node (so Zotero's truth flows in)
    """
    import re as _re

    def core_title(t):
        return _re.split(r'[(\uff08]', t or '', maxsplit=1)[0].strip()

    def slugify(t):
        """Convert a title to a stable slug for use as node ID."""
        t = (t or '').lower()
        # Keep CJK ideographs (\u4e00-\u9fff) + letters/digits, replace everything else with -
        t = _re.sub(r'[^\w\u4e00-\u9fff]+', '-', t, flags=_re.UNICODE)
        t = t.strip('-')
        return t[:60] or 'untitled'

    sources = corpus_data.get("sources", [])
    total = 0
    tags_attached = 0
    auto_created = 0
    for s in sources:
        title_key = s["title"][:60]
        core = core_title(s["title"])

        # 1. Exact label match
        row = conn.execute(
            "SELECT id FROM nodes WHERE type='source' AND label = ? LIMIT 1",
            (title_key,)
        ).fetchone()
        # 2. Match by core title (before first parenthesis)
        if not row and core and len(core) >= 4:
            row = conn.execute(
                "SELECT id FROM nodes WHERE type='source' AND label LIKE ? LIMIT 1",
                (f"{core}%",)
            ).fetchone()
        # 3. Substring fallback
        if not row:
            row = conn.execute(
                "SELECT id FROM nodes WHERE type='source' AND label LIKE ? LIMIT 1",
                (f"%{title_key[:30]}%",)
            ).fetchone()

        # 4. Not found → auto-create a source node
        # but only if it was actually read (≥1 highlight or comment); empty Zotero items stay out for now
        if not row:
            n_h = len(s.get('highlights') or [])
            if n_h == 0:
                continue  # not read, skip
            item_type = (s.get('item_type') or '').lower()
            subtype = 'book' if 'book' in item_type else 'paper'
            slug = slugify(core or s['title'])
            new_id = f"source:{slug}"
            # Avoid ID clashes: append a number if the slug already exists
            n = 0
            while conn.execute("SELECT 1 FROM nodes WHERE id = ?", (new_id,)).fetchone():
                n += 1
                new_id = f"source:{slug}-{n}"
            detail_parts = [subtype]
            if s.get('highlights_count'): detail_parts.append(f"{s['highlights_count']} highlights")
            if s.get('author'): detail_parts.append(f"Author: {s['author']}")
            if s.get('year'): detail_parts.append(str(s['year']))
            detail = " · ".join(detail_parts)
            try:
                year = int(s.get('year')) if s.get('year') else None
            except (TypeError, ValueError):
                year = None
            conn.execute("""
                INSERT INTO nodes
                  (id, type, subtype, label, detail, author, year, doi, venue,
                   highlights_count, is_data_confirmed, is_ai_generated)
                VALUES (?, 'source', ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
            """, (
                new_id, subtype, title_key, detail,
                s.get('author'), year, s.get('doi'), s.get('venue'),
                s.get('highlights_count') or 0,
            ))
            row = (new_id,)
            auto_created += 1

        src_id = row[0]
        # Attach Zotero tags to source node
        if s.get("tags"):
            conn.execute("UPDATE nodes SET zotero_tags = ? WHERE id = ?",
                         (json.dumps(s["tags"], ensure_ascii=False), src_id))
            tags_attached += 1
        # Highlights / underlines / notes / images
        for h in s.get("highlights", []):
            conn.execute("""
                INSERT INTO highlights_full
                  (source_id, page, text, color, reader_comment, annotation_type, image_path, is_standalone_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                src_id, h.get("page"), h.get("text"), None, h.get("reader_comment"),
                h.get("type"), h.get("image_path"),
                1 if h.get("is_standalone_note") else 0
            ))
            total += 1
    print(f"   Zotero tags attached to {tags_attached} sources")
    if auto_created:
        print(f"   ✚ auto-created {auto_created} new source nodes (Zotero items not yet in brain)")
    return total


def main():
    if not BRAIN.exists():
        raise SystemExit(f"❌ {BRAIN} not found. Run build_brain.py first.")
    if not CORPUS.exists():
        raise SystemExit(f"❌ {CORPUS} not found. Run extract_*.py first.")

    print(f"📥 ingest → {DB_PATH}")

    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA foreign_keys = ON")

    # Show pre-existing user state count
    pre = {}
    for t in USER_TABLES:
        try:
            pre[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.OperationalError:
            pre[t] = 0

    # Ensure schema is up-to-date (idempotent)
    ensure_columns(conn)
    # Reset content
    reset_content(conn)

    brain_data = json.loads(BRAIN.read_text(encoding="utf-8"))
    corpus_data = json.loads(CORPUS.read_text(encoding="utf-8"))

    nodes_n, edges_n, domains_n = ingest_brain_json(conn, brain_data)
    hl_n = ingest_corpus_json(conn, corpus_data)

    # Log this ingest
    from datetime import datetime
    conn.execute(
        "INSERT INTO actions_log (action, target_type, target_id, after_state) "
        "VALUES (?, ?, ?, ?)",
        ("ingest", "db", "all",
         json.dumps({"nodes": nodes_n, "edges": edges_n, "domains": domains_n,
                     "highlights": hl_n, "at": datetime.now().isoformat()}))
    )
    conn.commit()

    # Final counts
    counts = {}
    for t in CONTENT_TABLES:
        counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]

    print("📊 Content:")
    for k, v in counts.items():
        print(f"   {k}: {v}")
    print("📊 the user's effort (untouched):")
    for k, v in pre.items():
        print(f"   {k}: {v}")
    conn.close()


if __name__ == "__main__":
    main()
