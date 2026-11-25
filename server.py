#!/usr/bin/env python3
"""
server.py — unified Second Brain server
  GET  /*                  → static files (brain.html / brain.js / brain.json …)
  POST /api/explain        → Gemini agent
  GET  /api/health         → status

Start:
    ./serve.sh
"""
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

BRAIN_DIR = Path(__file__).resolve().parent

# ─────────────────────────── load .env ───────────────────────────
def load_dotenv(path):
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v
    return True

# Try common .env locations
_loaded_env = None
_env_candidates = [
    BRAIN_DIR / ".env",     # put GEMINI_API_KEY (and optional GEMINI_MODEL) here
    Path.home() / ".env",
]
for p in _env_candidates:
    if load_dotenv(p):
        _loaded_env = p
        # keep loading later ones too in case some only have partial keys, but stop on first match for the log
        break

API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash-exp")

# ─────────────────────────── Gemini SDK (google-genai) ──────────────────────────
GENAI_AVAILABLE = False
GENAI_ERROR = None
CLIENT = None
if API_KEY:
    try:
        from google import genai
        CLIENT = genai.Client(api_key=API_KEY)
        GENAI_AVAILABLE = True
    except ImportError:
        GENAI_ERROR = "missing dep: pip install google-genai"
    except Exception as e:
        GENAI_ERROR = f"{type(e).__name__}: {e}"
else:
    GENAI_ERROR = "no GEMINI_API_KEY in env or .env"

# ─────────────────────────── prompt + context ────────────────────
# Optional personal context: drop a `profile.txt` next to this file (it is
# gitignored) to tell the agent who you are and which projects you care about.
# Leave it absent for a fully generic assistant.
_PROFILE_PATH = BRAIN_DIR / "profile.txt"
USER_PROFILE = _PROFILE_PATH.read_text(encoding="utf-8").strip() if _PROFILE_PATH.exists() else ""

SYSTEM_INSTRUCTION = """You are the user's "second brain" assistant. They clicked a node in
their reading-knowledge graph and may have forgotten what it was, or want to explore it
further. Bring them back to the context they read it in, and point out possible connections
to their other notes, concepts, and projects.
{profile_block}
[This node]
{node_summary}

[Its neighbors in the graph]
{neighbors_summary}

[Related sources + original highlights]
{highlights}

Answer style:
- Concise, 2-4 short paragraphs. Reply in the same language the user writes in.
- A first answer can lead with "what this is + where it's from + which concept/project it connects to".
- For follow-ups, treat it as an ongoing conversation; you may reference earlier turns.
- If a node carries the user's own comment, quote their words directly.
- If you're unsure of the source, say so honestly ("inferred by AI, may be off").
- No filler, don't restate the question.
"""


def find_node(brain, node_id):
    return next((n for n in brain["nodes"] if n["id"] == node_id), None)


def find_neighbors(brain, node_id):
    out = []
    for l in brain["links"]:
        s, t = l["source"], l["target"]
        if isinstance(s, dict): s = s["id"]
        if isinstance(t, dict): t = t["id"]
        if s == node_id:
            n = find_node(brain, t)
            if n: out.append({"node": n, "rel": l.get("type"), "label": l.get("label")})
        elif t == node_id:
            n = find_node(brain, s)
            if n: out.append({"node": n, "rel": l.get("type"), "label": l.get("label")})
    return out


def title_matches(corpus_title, node_label):
    return corpus_title[:25] in node_label or node_label[:25] in corpus_title


def find_source_highlights_for_concept(brain, corpus, concept_id):
    out = []
    for l in brain["links"]:
        s, t = l["source"], l["target"]
        if isinstance(s, dict): s = s["id"]
        if isinstance(t, dict): t = t["id"]
        if t == concept_id and l.get("type") == "instantiates":
            src_node = find_node(brain, s)
            if src_node and src_node["type"] == "source":
                for cs in corpus["sources"]:
                    if title_matches(cs["title"], src_node["label"]):
                        out.append((src_node, cs["highlights"][:6]))
                        break
                else:
                    out.append((src_node, src_node.get("highlights", [])[:6]))
    return out


def build_context(brain, corpus, node_id, question):
    node = find_node(brain, node_id)
    if not node:
        return None

    neighbors = find_neighbors(brain, node_id)
    sources_with_highlights = []
    if node["type"] == "concept":
        sources_with_highlights = find_source_highlights_for_concept(brain, corpus, node_id)
    elif node["type"] == "source":
        for cs in corpus["sources"]:
            if title_matches(cs["title"], node["label"]):
                sources_with_highlights = [(node, cs["highlights"][:10])]
                break
        if not sources_with_highlights:
            sources_with_highlights = [(node, node.get("highlights", [])[:10])]

    parts = [
        f"- Type: {node['type']}" + (f" / {node.get('subtype')}" if node.get('subtype') else ''),
        f"- Label: {node['label']}",
    ]
    if node.get("detail"):    parts.append(f"- Detail: {node['detail']}")
    if node.get("reader_comment"): parts.append(f"- 💬 Reader's note: {node['reader_comment']}")
    if node.get("page"):      parts.append(f"- Page: p.{node['page']}")
    if node.get("domains"):   parts.append(f"- Domains: {', '.join(node['domains'])}")
    node_summary = "\n".join(parts)

    if neighbors:
        neighbors_summary = "\n".join(
            f"- ({n['rel']}) {n['node']['label']}" + (f" — {n['label']}" if n.get('label') else '')
            for n in neighbors[:12]
        )
    else:
        neighbors_summary = "(none)"

    highlights_blocks = []
    for src_node, hs in sources_with_highlights[:3]:
        block = [f"📚 {src_node['label']}"]
        for h in hs:
            block.append(f"  - p.{h.get('page', '?')}: \"{h['text'][:200]}\"")
            if h.get("reader_comment"):
                block.append(f"    💬 note: {h['reader_comment']}")
        highlights_blocks.append("\n".join(block))
    highlights = "\n\n".join(highlights_blocks) or "(no direct source highlights found)"

    profile_block = f"\n[About the user]\n{USER_PROFILE}\n" if USER_PROFILE else ""
    system = SYSTEM_INSTRUCTION.format(
        profile_block=profile_block,
        node_summary=node_summary,
        neighbors_summary=neighbors_summary,
        highlights=highlights,
    )
    user_q = (question or "").strip() or "What is this? Why is it in my brain, and how might it connect to what I'm working on?"
    return system, user_q


def load_brain():
    """Live brain data from DB — picks up new nodes/edges created via API."""
    with _db_lock:
        conn = get_db()
        try:
            return fetch_graph(conn)
        finally:
            conn.close()

def load_corpus():
    """Live corpus from DB — includes manually-added books and excerpts."""
    with _db_lock:
        conn = get_db()
        try:
            sources_map = {}
            for row in conn.execute("SELECT id, label FROM nodes WHERE type='source'"):
                sources_map[row[0]] = {"title": row[1], "highlights": []}
            for h in conn.execute("SELECT source_id, page, text, reader_comment FROM highlights_full"):
                if h[0] in sources_map:
                    sources_map[h[0]]["highlights"].append({
                        "page": h[1], "text": h[2], "reader_comment": h[3]
                    })
            return {"sources": list(sources_map.values())}
        finally:
            conn.close()


# ═════════════════════════ DB layer ═════════════════════════
DB_PATH = BRAIN_DIR / "brain.db"
_db_lock = threading.Lock()  # SQLite handles concurrency OK but be safe under threading server

def get_db():
    """Thread-local connection (sqlite3.connect creates a new conn each call)."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")  # wait up to 5s when locked instead of failing immediately
    conn.execute("PRAGMA journal_mode = WAL")   # concurrent reads/writes
    conn.row_factory = sqlite3.Row
    return conn


def log_action(conn, action, target_type, target_id, before, after):
    conn.execute("""
        INSERT INTO actions_log (action, target_type, target_id, before_state, after_state)
        VALUES (?, ?, ?, ?, ?)
    """, (action, target_type, target_id,
          json.dumps(before, ensure_ascii=False) if before is not None else None,
          json.dumps(after, ensure_ascii=False) if after is not None else None))


def fetch_graph(conn):
    """Reconstruct brain.json-shaped data from DB (for frontend)."""
    # Nodes
    nodes = []
    for row in conn.execute("SELECT * FROM nodes"):
        n = dict(row)
        # adapt fields
        n_out = {
            "id": n["id"],
            "type": n["type"],
            "label": n["label"],
        }
        if n["subtype"]: n_out["subtype"] = n["subtype"]
        if n["detail"]: n_out["detail"] = n["detail"]
        if n["author"]: n_out["author"] = n["author"]
        if n["year"]: n_out["year"] = n["year"]
        if n["doi"]: n_out["doi"] = n["doi"]
        if n["venue"]: n_out["venue"] = n["venue"]
        if n["page"]: n_out["page"] = n["page"]
        if n["weight"]: n_out["weight"] = n["weight"]
        if n["highlights_count"]: n_out["highlights_count"] = n["highlights_count"]
        if n["reader_comment"]: n_out["reader_comment"] = n["reader_comment"]
        if n["is_data_confirmed"]: n_out["confirmed"] = True
        # Zotero tags (JSON-encoded array in DB → list in JSON output)
        if n["zotero_tags"]:
            try:
                tag_list = json.loads(n["zotero_tags"])
                if isinstance(tag_list, list) and tag_list:
                    n_out["zotero_tags"] = tag_list
            except Exception: pass

        # Domains
        doms = [r[0] for r in conn.execute(
            "SELECT domain_id FROM node_domains WHERE node_id=?", (n["id"],))]
        if doms: n_out["domains"] = doms

        # Source nodes: only TOP highlights for initial graph load (lean payload).
        # Full list is fetched on-demand via /api/nodes/<id>/highlights.
        if n["type"] == "source":
            highs = []
            for h in conn.execute("""
                SELECT page, text, reader_comment, annotation_type, image_path, is_standalone_note
                FROM highlights_full
                WHERE source_id = ?
                ORDER BY (reader_comment IS NULL), page
                LIMIT 6
            """, (n["id"],)):
                hd = {"page": h[0], "text": h[1]}
                if h[2]: hd["reader_comment"] = h[2]
                if h[3]: hd["annotation_type"] = h[3]
                if h[4]: hd["image_path"] = h[4]
                if h[5]: hd["is_standalone_note"] = True
                highs.append(hd)
            if highs: n_out["highlights"] = highs
        nodes.append(n_out)

    # Edges (include DB id for frontend confirmation tracking)
    edges = []
    for row in conn.execute(
        "SELECT id, source_node_id, target_node_id, edge_type, label, is_data_confirmed FROM edges"
    ):
        e = {
            "id": row[0],
            "source": row[1],
            "target": row[2],
            "type": row[3],
        }
        if row[4]: e["label"] = row[4]
        if row[5]: e["confirmed"] = True
        edges.append(e)

    # Domains with counts
    domains = []
    for row in conn.execute("SELECT id, label, color FROM domains"):
        cnt = conn.execute(
            "SELECT COUNT(*) FROM node_domains WHERE domain_id=?", (row[0],)
        ).fetchone()[0]
        domains.append({"id": row[0], "label": row[1], "color": row[2], "count": cnt})
    domains.sort(key=lambda d: -d["count"])

    return {
        "meta": {
            "domains": domains,
            "schema_version": 1,
        },
        "nodes": nodes,
        "links": edges,
    }


def fetch_state(conn):
    """All of the user's effort, ready to merge into frontend state."""
    state = {
        "node_confirmations": {},
        "edge_confirmations": {},   # key by integer edge id (as string)
        "node_notes": {},
        "node_renames": {},
        "answers": {},
    }
    for r in conn.execute("SELECT node_id, status, updated_at FROM node_confirmations"):
        state["node_confirmations"][r[0]] = r[1]
    for r in conn.execute("SELECT edge_id, status FROM edge_confirmations"):
        state["edge_confirmations"][str(r[0])] = r[1]
    for r in conn.execute("SELECT node_id, text, updated_at FROM node_notes"):
        state["node_notes"][r[0]] = {"text": r[1], "updated": r[2]}
    for r in conn.execute("SELECT node_id, custom_label, updated_at FROM node_renames"):
        state["node_renames"][r[0]] = r[1]
    for r in conn.execute("SELECT question_id, text FROM answers"):
        state["answers"][r[0]] = r[1]
    return state


# ── Mutations (called from API handlers) ──
def set_node_confirmation(conn, node_id, status):
    before = conn.execute(
        "SELECT status FROM node_confirmations WHERE node_id=?", (node_id,)
    ).fetchone()
    before = before[0] if before else None
    if status is None or status == "pending":
        conn.execute("DELETE FROM node_confirmations WHERE node_id=?", (node_id,))
    else:
        conn.execute("""
            INSERT INTO node_confirmations (node_id, status, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
              status=excluded.status, updated_at=excluded.updated_at
        """, (node_id, status, datetime.now().isoformat()))
    log_action(conn, f"node_{status or 'pending'}", "node", node_id,
               {"status": before}, {"status": status})
    conn.commit()

def set_edge_confirmation(conn, edge_id, status):
    before = conn.execute(
        "SELECT status FROM edge_confirmations WHERE edge_id=?", (edge_id,)
    ).fetchone()
    before = before[0] if before else None
    if status is None or status == "pending":
        conn.execute("DELETE FROM edge_confirmations WHERE edge_id=?", (edge_id,))
    else:
        conn.execute("""
            INSERT INTO edge_confirmations (edge_id, status, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(edge_id) DO UPDATE SET
              status=excluded.status, updated_at=excluded.updated_at
        """, (edge_id, status, datetime.now().isoformat()))
    log_action(conn, f"edge_{status or 'pending'}", "edge", str(edge_id),
               {"status": before}, {"status": status})
    conn.commit()

def set_node_note(conn, node_id, text):
    before = conn.execute(
        "SELECT text FROM node_notes WHERE node_id=?", (node_id,)
    ).fetchone()
    before = before[0] if before else None
    text = (text or "").strip()
    if not text:
        conn.execute("DELETE FROM node_notes WHERE node_id=?", (node_id,))
    else:
        conn.execute("""
            INSERT INTO node_notes (node_id, text, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
              text=excluded.text, updated_at=excluded.updated_at
        """, (node_id, text, datetime.now().isoformat()))
    log_action(conn, "note_save", "node", node_id, {"text": before}, {"text": text})
    conn.commit()
    return text

def set_node_rename(conn, node_id, label):
    before = conn.execute(
        "SELECT custom_label FROM node_renames WHERE node_id=?", (node_id,)
    ).fetchone()
    before = before[0] if before else None
    label = (label or "").strip()
    if not label:
        conn.execute("DELETE FROM node_renames WHERE node_id=?", (node_id,))
    else:
        conn.execute("""
            INSERT INTO node_renames (node_id, custom_label, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
              custom_label=excluded.custom_label, updated_at=excluded.updated_at
        """, (node_id, label, datetime.now().isoformat()))
    log_action(conn, "rename", "node", node_id, {"label": before}, {"label": label})
    conn.commit()
    return label

def merge_node_into(conn, source_id, target_id):
    """Merge source_id INTO target_id: re-point edges, migrate state, delete source.
    target_id wins for state conflicts."""
    if source_id == target_id:
        raise ValueError("can't merge a node into itself")
    src = conn.execute("SELECT id, label, type FROM nodes WHERE id=?", (source_id,)).fetchone()
    tgt = conn.execute("SELECT id, label, type FROM nodes WHERE id=?", (target_id,)).fetchone()
    if not src or not tgt:
        raise ValueError("source or target node not found")

    # 1) Edges: re-point any edge endpoint from source → target
    #    Avoid self-loops and duplicates
    edges = conn.execute("""
        SELECT id, source_node_id, target_node_id, edge_type, label
        FROM edges
        WHERE source_node_id=? OR target_node_id=?
    """, (source_id, source_id)).fetchall()
    moved = 0
    dropped = 0
    for eid, s, t, etype, elabel in edges:
        new_s = target_id if s == source_id else s
        new_t = target_id if t == source_id else t
        if new_s == new_t:
            # self-loop after merge → drop
            conn.execute("DELETE FROM edges WHERE id=?", (eid,))
            conn.execute("DELETE FROM edge_confirmations WHERE edge_id=?", (eid,))
            dropped += 1
            continue
        # Check for duplicate
        dup = conn.execute("""
            SELECT id FROM edges WHERE source_node_id=? AND target_node_id=? AND edge_type=?
        """, (new_s, new_t, etype)).fetchone()
        if dup and dup[0] != eid:
            # Duplicate exists, drop this one
            conn.execute("DELETE FROM edges WHERE id=?", (eid,))
            conn.execute("DELETE FROM edge_confirmations WHERE edge_id=?", (eid,))
            dropped += 1
        else:
            conn.execute("""
                UPDATE edges SET source_node_id=?, target_node_id=? WHERE id=?
            """, (new_s, new_t, eid))
            moved += 1

    # 2) node_confirmations: if target has none, inherit source's
    tgt_conf = conn.execute("SELECT status FROM node_confirmations WHERE node_id=?", (target_id,)).fetchone()
    src_conf = conn.execute("SELECT status FROM node_confirmations WHERE node_id=?", (source_id,)).fetchone()
    if not tgt_conf and src_conf:
        conn.execute("INSERT INTO node_confirmations (node_id, status) VALUES (?, ?)",
                     (target_id, src_conf[0]))
    conn.execute("DELETE FROM node_confirmations WHERE node_id=?", (source_id,))

    # 3) node_notes: append source's note to target's
    src_note = conn.execute("SELECT text FROM node_notes WHERE node_id=?", (source_id,)).fetchone()
    if src_note and src_note[0]:
        tgt_note = conn.execute("SELECT text FROM node_notes WHERE node_id=?", (target_id,)).fetchone()
        merged_text = (tgt_note[0] + "\n\n--- merged from " + src[1] + " ---\n" + src_note[0]) if tgt_note and tgt_note[0] else src_note[0]
        conn.execute("""
            INSERT INTO node_notes (node_id, text) VALUES (?, ?)
            ON CONFLICT(node_id) DO UPDATE SET text=excluded.text, updated_at=CURRENT_TIMESTAMP
        """, (target_id, merged_text))
    conn.execute("DELETE FROM node_notes WHERE node_id=?", (source_id,))

    # 4) node_renames: if target has no rename, take source's
    tgt_rn = conn.execute("SELECT custom_label FROM node_renames WHERE node_id=?", (target_id,)).fetchone()
    src_rn = conn.execute("SELECT custom_label FROM node_renames WHERE node_id=?", (source_id,)).fetchone()
    if not tgt_rn and src_rn:
        conn.execute("INSERT INTO node_renames (node_id, custom_label) VALUES (?, ?)",
                     (target_id, src_rn[0]))
    conn.execute("DELETE FROM node_renames WHERE node_id=?", (source_id,))

    # 5) answers: move (for question nodes)
    if src[2] == 'question':
        src_ans = conn.execute("SELECT text FROM answers WHERE question_id=?", (source_id,)).fetchone()
        if src_ans:
            tgt_ans = conn.execute("SELECT text FROM answers WHERE question_id=?", (target_id,)).fetchone()
            if not tgt_ans:
                conn.execute("INSERT INTO answers (question_id, text) VALUES (?, ?)", (target_id, src_ans[0]))
        conn.execute("DELETE FROM answers WHERE question_id=?", (source_id,))

    # 6) agent_messages: re-point to target
    conn.execute("UPDATE agent_messages SET node_id=? WHERE node_id=?", (target_id, source_id))

    # 7) node_domains: union into target
    src_doms = [r[0] for r in conn.execute("SELECT domain_id FROM node_domains WHERE node_id=?", (source_id,))]
    for d in src_doms:
        conn.execute("INSERT OR IGNORE INTO node_domains (node_id, domain_id) VALUES (?, ?)", (target_id, d))
    conn.execute("DELETE FROM node_domains WHERE node_id=?", (source_id,))

    # 8) Append source's detail to target's if target has none, or append as note
    src_detail = conn.execute("SELECT detail FROM nodes WHERE id=?", (source_id,)).fetchone()[0]
    tgt_detail = conn.execute("SELECT detail FROM nodes WHERE id=?", (target_id,)).fetchone()[0]
    if src_detail and src_detail.strip() and src_detail != tgt_detail:
        merged_detail = src_detail if not tgt_detail else (tgt_detail + "\n\n[merged from " + src[1] + "] " + src_detail)
        conn.execute("UPDATE nodes SET detail=? WHERE id=?", (merged_detail, target_id))

    # 9) highlights_full: re-point source's highlights to target (avoids FK failures on delete)
    conn.execute("UPDATE highlights_full SET source_id=? WHERE source_id=?", (target_id, source_id))

    # 10) Finally delete the source node
    conn.execute("DELETE FROM nodes WHERE id=?", (source_id,))

    log_action(conn, "node_merge", "node", source_id,
               {"source": src[1], "edges_moved": moved, "edges_dropped": dropped},
               {"merged_into": target_id, "target_label": tgt[1]})
    conn.commit()
    return {"moved": moved, "dropped": dropped, "source_label": src[1], "target_label": tgt[1]}


def find_context_for_node(conn, node_id, max_depth=2, max_sources=4, max_hl_per_source=4):
    """Find related source nodes (1-2 hops) and pull highlights RELEVANT to this node.
    Different from showing source's generic top-10 highlights — finds highlights that match
    this concept's label/keywords, so each concept's sources are unique."""
    n = conn.execute("SELECT label, detail FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not n:
        return []
    label = (n[0] or "").strip()
    detail = (n[1] or "").strip()

    # Build search terms (same logic as discover_related)
    terms = set()
    if label:
        terms.add(label.lower())
        for w in re.split(r'[\s/·()\uff08\uff09,\uff0c\u3002\-\uff1a:\u3001'']+', label):
            if len(w) >= 2:
                terms.add(w.lower())
    # Don't search detail (too generic — picks up boilerplate)

    # BFS for source nodes within max_depth
    visited = {node_id}
    queue = [(node_id, 0)]
    found_sources = []  # [(source_id, source_label, hops)]
    while queue:
        cur, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        edges = conn.execute("""
            SELECT source_node_id, target_node_id FROM edges
            WHERE source_node_id=? OR target_node_id=?
        """, (cur, cur)).fetchall()
        for s, t in edges:
            other = t if s == cur else s
            if other in visited: continue
            visited.add(other)
            row = conn.execute("SELECT type, subtype, label FROM nodes WHERE id=?", (other,)).fetchone()
            if not row: continue
            if row[0] == 'source':
                found_sources.append({
                    "id": other, "label": row[2], "subtype": row[1], "hops": depth + 1
                })
            else:
                queue.append((other, depth + 1))

    # Rank sources by closer hops, then by # of user comments
    found_sources.sort(key=lambda s: s["hops"])
    found_sources = found_sources[:max_sources]

    # For each source, pull RELEVANT highlights from highlights_full
    contexts = []
    for s in found_sources:
        highlights = []
        # 1. Strongly prefer highlights matching search terms (label keywords)
        if terms:
            term_clauses = " OR ".join(["text LIKE ?" for _ in terms]) + " OR " + \
                           " OR ".join(["reader_comment LIKE ?" for _ in terms])
            params = [s["id"]] + [f"%{t}%" for t in terms] + [f"%{t}%" for t in terms]
            rows = conn.execute(f"""
                SELECT page, text, reader_comment FROM highlights_full
                WHERE source_id = ? AND ({term_clauses})
                ORDER BY (reader_comment IS NULL), page
                LIMIT ?
            """, params + [max_hl_per_source]).fetchall()
            for r in rows:
                highlights.append({"page": r[0], "text": r[1], "reader_comment": r[2]})

        # 2. If nothing matched, fall back to top user-commented highlights
        if len(highlights) < 2:
            need = max_hl_per_source - len(highlights)
            seen_pages = {h["page"] for h in highlights}
            rows = conn.execute("""
                SELECT page, text, reader_comment FROM highlights_full
                WHERE source_id = ?
                ORDER BY (reader_comment IS NULL), page
                LIMIT ?
            """, (s["id"], need * 2)).fetchall()
            for r in rows:
                if r[0] in seen_pages: continue
                highlights.append({"page": r[0], "text": r[1], "reader_comment": r[2]})
                if len(highlights) >= max_hl_per_source: break

        if highlights:
            contexts.append({
                "source": {"id": s["id"], "label": s["label"], "subtype": s["subtype"]},
                "hops": s["hops"],
                "highlights": highlights,
            })
    return contexts


def set_node_detail(conn, node_id, text):
    """Edit a node's detail (description). Persists to nodes table."""
    row = conn.execute("SELECT detail FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        return False
    before = row[0]
    text = (text or "").strip() or None
    conn.execute("UPDATE nodes SET detail=? WHERE id=?", (text, node_id))
    log_action(conn, "detail_edit", "node", node_id, {"detail": before}, {"detail": text})
    conn.commit()
    return True


def set_node_type(conn, node_id, new_type, new_subtype=None):
    """Change a node's type (e.g., concept → question)."""
    if new_type not in ('concept', 'question', 'source', 'highlight', 'project', 'comment'):
        raise ValueError(f"invalid type: {new_type}")
    row = conn.execute("SELECT type, subtype FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        return False
    before = {"type": row[0], "subtype": row[1]}
    after = {"type": new_type, "subtype": new_subtype}
    if new_type == 'source':
        if new_subtype not in ('book', 'paper'):
            raise ValueError("source requires subtype")
    else:
        new_subtype = None
    conn.execute("UPDATE nodes SET type=?, subtype=? WHERE id=?", (new_type, new_subtype, node_id))
    log_action(conn, "type_change", "node", node_id, before, after)
    conn.commit()
    return True


def set_node_subtype(conn, node_id, subtype):
    """Override a source node's subtype (book/paper). Persists to nodes table."""
    row = conn.execute("SELECT type, subtype FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not row:
        return False
    if row[0] != "source":
        return False
    before = row[1]
    conn.execute("UPDATE nodes SET subtype=? WHERE id=?", (subtype, node_id))
    log_action(conn, "subtype_change", "node", node_id, {"subtype": before}, {"subtype": subtype})
    conn.commit()
    return True


def extract_from_text(conn, text, max_existing_nodes=400):
    """Send pasted text to Gemini, get structured {concepts, questions, comments}."""
    if not GENAI_AVAILABLE:
        raise RuntimeError("Gemini not configured")
    # Get all existing node candidates for comment-matching
    existing = conn.execute("""
        SELECT id, type, label FROM nodes
        WHERE type IN ('concept', 'project', 'source')
        ORDER BY type, label
        LIMIT ?
    """, (max_existing_nodes,)).fetchall()
    existing_list = "\n".join(f"  - {r[0]} ({r[1]}): {r[2]}" for r in existing)

    # Active domain list for concept tagging suggestion
    active_domains = [r[0] for r in conn.execute("SELECT id FROM domains")]

    system = f"""You are a structured-extraction assistant for the user's second brain.

The user pasted a chunk of text copied from anywhere — notes, email, a document, a stray
thought. Parse it into three kinds of items:

1. **concepts** — a node they want to stand up (a "thing" worth returning to / citing)
   - label: short, a few words
   - detail: one short description (why they care / how it relates to their work)
   - domains: pick 0-3 from: {", ".join(active_domains)}

2. **questions** — open questions worth answering (usually end with a question mark)
   - label: the question itself
   - detail: background / why it's being asked

3. **comments** — a reaction to an **existing node** (not a standalone concept, but a
   specific thought about a concept/source that already exists)
   - text: the full thought
   - attach_to: the ID of an existing node (must be chosen from the list below)

If the text is too short or has nothing of a given kind, leave that array empty.
**Do not invent attach_to IDs** — use only IDs from the list below.

Existing nodes ({len(existing)} total):
{existing_list}
"""

    from google.genai import types as gt
    schema = {
        "type": "object",
        "properties": {
            "concepts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "detail": {"type": "string"},
                        "domains": {"type": "array", "items": {"type": "string"}}
                    },
                    "required": ["label"]
                }
            },
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "detail": {"type": "string"}
                    },
                    "required": ["label"]
                }
            },
            "comments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "attach_to": {"type": "string"}
                    },
                    "required": ["text", "attach_to"]
                }
            }
        }
    }
    response = CLIENT.models.generate_content(
        model=MODEL_NAME,
        contents=[{"role": "user", "parts": [{"text": text}]}],
        config=gt.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_schema=schema,
        ),
    )
    return json.loads(response.text)


def discover_related(conn, node_id, limit=20):
    """Full-DB textual scan: find nodes that mention this node's label/detail.
    Returns ranked candidates with match snippets."""
    n = conn.execute("SELECT label, detail FROM nodes WHERE id=?", (node_id,)).fetchone()
    if not n:
        return []
    label = (n[0] or "").strip()
    detail = (n[1] or "").strip()
    # Build search terms
    terms = set()
    if label:
        terms.add(label)
        # Split label into sub-words (avoid 1-char tokens which match too much)
        for w in re.split(r'[\s/·()\uff08\uff09,\uff0c\u3002\-\uff1a:\u3001]+', label):
            if len(w) >= 2:
                terms.add(w.lower())
    if not terms:
        return []

    by_id = {}  # node_id -> aggregated info
    for term in terms:
        like = f"%{term}%"
        # Match nodes' label / detail / reader_comment
        for r in conn.execute("""
            SELECT id, type, subtype, label, detail
            FROM nodes
            WHERE id != ? AND (label LIKE ? OR detail LIKE ? OR reader_comment LIKE ?)
            LIMIT 40
        """, (node_id, like, like, like)):
            entry = by_id.setdefault(r[0], {
                "id": r[0], "type": r[1], "subtype": r[2], "label": r[3],
                "matched_terms": set(), "match_count": 0, "snippet": None
            })
            entry["matched_terms"].add(term)
            entry["match_count"] += 1
            if not entry["snippet"] and r[4] and term.lower() in (r[4] or "").lower():
                # extract a short snippet around the match
                idx = (r[4] or "").lower().find(term.lower())
                start = max(0, idx - 30)
                end = min(len(r[4]), idx + len(term) + 50)
                entry["snippet"] = ("…" if start > 0 else "") + r[4][start:end] + ("…" if end < len(r[4]) else "")

        # Match highlights_full → bubble up the source node
        for r in conn.execute("""
            SELECT n.id, n.type, n.subtype, n.label, h.page, h.text, h.reader_comment
            FROM highlights_full h
            JOIN nodes n ON h.source_id = n.id
            WHERE n.id != ? AND (h.text LIKE ? OR h.reader_comment LIKE ?)
            LIMIT 40
        """, (node_id, like, like)):
            entry = by_id.setdefault(r[0], {
                "id": r[0], "type": r[1], "subtype": r[2], "label": r[3],
                "matched_terms": set(), "match_count": 0, "snippet": None
            })
            entry["matched_terms"].add(term)
            entry["match_count"] += 1
            if not entry["snippet"]:
                src_text = r[6] or r[5] or ""
                idx = src_text.lower().find(term.lower())
                if idx >= 0:
                    start = max(0, idx - 30)
                    end = min(len(src_text), idx + len(term) + 50)
                    entry["snippet"] = f"p.{r[4]} " + ("…" if start > 0 else "") + src_text[start:end] + ("…" if end < len(src_text) else "")

    out = list(by_id.values())
    for o in out:
        o["matched_terms"] = sorted(o["matched_terms"])
    out.sort(key=lambda x: (-x["match_count"], x["label"] or ""))
    # Filter out already-connected
    already = set()
    for r in conn.execute("""
        SELECT CASE WHEN source_node_id=? THEN target_node_id ELSE source_node_id END
        FROM edges WHERE source_node_id=? OR target_node_id=?
    """, (node_id, node_id, node_id)):
        already.add(r[0])
    out = [o for o in out if o["id"] not in already]
    return out[:limit]


def create_user_node(conn, node_type, label, detail=None, weight=None, domains=None,
                     subtype=None, author=None, year=None, doi=None, venue=None):
    """Create a user-authored node. Always confirmed (it's hers)."""
    if node_type not in ('concept', 'question', 'source', 'comment'):
        raise ValueError(f"unsupported type for user creation: {node_type}")
    if node_type == 'source' and subtype not in ('book', 'paper'):
        raise ValueError("source requires subtype (book or paper)")
    if not label or not label.strip():
        raise ValueError("label required")
    label = label.strip()
    import time
    new_id = f"{node_type}:user-{int(time.time() * 1000)}"
    try: year_int = int(year) if year else None
    except (ValueError, TypeError): year_int = None
    conn.execute("""
        INSERT INTO nodes (id, type, subtype, label, detail, weight, author, year, doi, venue,
                          is_data_confirmed, is_ai_generated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
    """, (new_id, node_type, subtype, label, detail or None, weight or 1,
          author or None, year_int, doi or None, venue or None))
    for dom in (domains or []):
        conn.execute("INSERT OR IGNORE INTO node_domains (node_id, domain_id) VALUES (?, ?)",
                     (new_id, dom))
    log_action(conn, "node_create", "node", new_id, None,
               {"type": node_type, "subtype": subtype, "label": label, "detail": detail,
                "domains": domains, "author": author, "year": year, "doi": doi})
    conn.commit()
    return new_id


def create_user_edge(conn, source_id, target_id, edge_type, label):
    """Create a new edge from the user. Mark as data-confirmed (it's hers by definition)."""
    # Check duplicate
    existing = conn.execute("""
        SELECT id FROM edges WHERE source_node_id=? AND target_node_id=? AND edge_type=?
    """, (source_id, target_id, edge_type)).fetchone()
    if existing:
        return {"id": existing[0], "duplicate": True}
    # Validate both nodes exist
    if not conn.execute("SELECT 1 FROM nodes WHERE id=?", (source_id,)).fetchone():
        raise ValueError(f"source node {source_id} not found")
    if not conn.execute("SELECT 1 FROM nodes WHERE id=?", (target_id,)).fetchone():
        raise ValueError(f"target node {target_id} not found")
    cur = conn.execute("""
        INSERT INTO edges (source_node_id, target_node_id, edge_type, label, is_data_confirmed)
        VALUES (?, ?, ?, ?, 1)
    """, (source_id, target_id, edge_type, label or None))
    new_id = cur.lastrowid
    log_action(conn, "edge_create", "edge", str(new_id), None,
               {"source": source_id, "target": target_id, "type": edge_type, "label": label})
    conn.commit()
    return {"id": new_id, "duplicate": False}


def delete_user_edge(conn, edge_id):
    """Delete an edge (only user-created ones, AI ones get rejected via confirmation)."""
    row = conn.execute("SELECT source_node_id, target_node_id, edge_type, label, is_data_confirmed FROM edges WHERE id=?", (edge_id,)).fetchone()
    if not row:
        return False
    log_action(conn, "edge_delete", "edge", str(edge_id),
               {"source": row[0], "target": row[1], "type": row[2], "label": row[3]}, None)
    conn.execute("DELETE FROM edges WHERE id=?", (edge_id,))
    conn.execute("DELETE FROM edge_confirmations WHERE edge_id=?", (edge_id,))
    conn.commit()
    return True


def set_answer(conn, question_id, text):
    before = conn.execute(
        "SELECT text FROM answers WHERE question_id=?", (question_id,)
    ).fetchone()
    before = before[0] if before else None
    text = (text or "").strip()
    if not text:
        conn.execute("DELETE FROM answers WHERE question_id=?", (question_id,))
    else:
        conn.execute("""
            INSERT INTO answers (question_id, text, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(question_id) DO UPDATE SET
              text=excluded.text, updated_at=excluded.updated_at
        """, (question_id, text, datetime.now().isoformat()))
    log_action(conn, "answer_save", "question", question_id,
               {"text": before}, {"text": text})
    conn.commit()
    return text


# ─────────────────────────── HTTP handler ────────────────────────
class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Only log API requests; stay quiet on static files
        try:
            first = str(args[0]) if args else ''
            if '/api/' in first:
                sys.stderr.write(f"  {fmt % args}\n")
        except Exception:
            pass

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(BRAIN_DIR), **kw)

    # --- API routes ---
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def end_headers(self):
        # Defeat browser caching for dev: every fetch gets fresh content
        if self.path.endswith(('.html', '.js', '.json', '.css')) or self.path == '/':
            self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Expires', '0')
        super().end_headers()

    def _send_json(self, status, payload):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        if self.path == "/api/health":
            return self._send_json(200, {
                "ok": GENAI_AVAILABLE,
                "model": MODEL_NAME if GENAI_AVAILABLE else None,
                "error": GENAI_ERROR if not GENAI_AVAILABLE else None,
                "env_loaded": str(_loaded_env) if _loaded_env else None,
                "db": str(DB_PATH) if DB_PATH.exists() else None,
            })
        if self.path == "/api/graph":
            with _db_lock:
                conn = get_db()
                try:
                    data = fetch_graph(conn)
                finally:
                    conn.close()
            return self._send_json(200, data)
        if self.path == "/api/state":
            with _db_lock:
                conn = get_db()
                try:
                    data = fetch_state(conn)
                finally:
                    conn.close()
            return self._send_json(200, data)
        # /api/nodes/<id>/context  → concept-specific sources (relevant highlights)
        m = re.match(r"^/api/nodes/([^/]+)/context$", self.path)
        if m:
            nid = unquote(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    ok = conn.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone()
                    if not ok:
                        return self._send_json(404, {"error": "node not found"})
                    out = find_context_for_node(conn, nid)
                    return self._send_json(200, {"contexts": out})
                finally:
                    conn.close()

        # /api/nodes/<id>/highlights  → full highlights list (lazy-loaded by sidebar)
        m = re.match(r"^/api/nodes/([^/]+)/highlights$", self.path)
        if m:
            nid = unquote(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    rows = conn.execute("""
                        SELECT page, text, reader_comment, annotation_type, image_path, is_standalone_note
                        FROM highlights_full
                        WHERE source_id = ?
                        ORDER BY (reader_comment IS NULL), page
                    """, (nid,)).fetchall()
                finally:
                    conn.close()
            out = []
            for r in rows:
                hd = {"page": r[0], "text": r[1]}
                if r[2]: hd["reader_comment"] = r[2]
                if r[3]: hd["annotation_type"] = r[3]
                if r[4]: hd["image_path"] = r[4]
                if r[5]: hd["is_standalone_note"] = True
                out.append(hd)
            return self._send_json(200, {"highlights": out})

        # /api/nodes/<id>/messages  → conversation history with the agent
        m = re.match(r"^/api/nodes/([^/]+)/messages$", self.path)
        if m:
            nid = unquote(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    rows = conn.execute("""
                        SELECT role, content, created_at FROM agent_messages
                        WHERE node_id=? ORDER BY id ASC
                    """, (nid,)).fetchall()
                finally:
                    conn.close()
            return self._send_json(200, {"messages": [
                {"role": r[0], "content": r[1], "at": r[2]} for r in rows
            ]})

        # /api/nodes/<id>/discover  → DB text scan for related nodes
        m = re.match(r"^/api/nodes/([^/]+)/discover$", self.path)
        if m:
            nid = unquote(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    ok = conn.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone()
                    if not ok:
                        return self._send_json(404, {"error": "node not found"})
                    out = discover_related(conn, nid)
                    return self._send_json(200, {"candidates": out})
                finally:
                    conn.close()
        # Otherwise: static file
        return super().do_GET()

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0: return {}
        try:
            return json.loads(self.rfile.read(length))
        except Exception:
            return None

    def do_POST(self):
        # ── State mutation endpoints ──
        # /api/state/node/<id>/confirm    {status: "confirmed"|"rejected"|null}
        # /api/state/node/<id>/note       {text}
        # /api/state/node/<id>/rename     {label}
        # /api/state/edge/<edge_id>/confirm  {status}
        # /api/state/question/<id>/answer {text}
        # /api/nodes/<id>/messages/clear  → wipe conversation
        m = re.match(r"^/api/nodes/([^/]+)/messages/clear$", self.path)
        if m:
            nid = unquote(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    conn.execute("DELETE FROM agent_messages WHERE node_id=?", (nid,))
                    conn.commit()
                finally:
                    conn.close()
            return self._send_json(200, {"ok": True})

        if self.path.startswith("/api/state/"):
            body = self._read_json_body()
            if body is None:
                return self._send_json(400, {"error": "bad JSON"})

            m = re.match(r"^/api/state/node/([^/]+)/(confirm|note|rename|subtype|detail|domains|type)$", self.path)
            if m:
                nid = unquote(m.group(1))  # decode %3A → :
                op  = m.group(2)
                with _db_lock:
                    conn = get_db()
                    try:
                        # validate node exists
                        ok = conn.execute("SELECT 1 FROM nodes WHERE id=?", (nid,)).fetchone()
                        if not ok:
                            return self._send_json(404, {"error": f"node {nid} not found"})
                        if op == "confirm":
                            set_node_confirmation(conn, nid, body.get("status"))
                        elif op == "note":
                            set_node_note(conn, nid, body.get("text", ""))
                        elif op == "rename":
                            set_node_rename(conn, nid, body.get("label", ""))
                        elif op == "subtype":
                            ok = set_node_subtype(conn, nid, body.get("subtype"))
                            if not ok:
                                return self._send_json(400, {"error": "only source nodes have subtype"})
                        elif op == "detail":
                            set_node_detail(conn, nid, body.get("text", ""))
                        elif op == "type":
                            try:
                                ok = set_node_type(conn, nid, body.get("type"), body.get("subtype"))
                                if not ok:
                                    return self._send_json(400, {"error": "type change failed"})
                            except ValueError as e:
                                return self._send_json(400, {"error": str(e)})
                        elif op == "domains":
                            before = [r[0] for r in conn.execute("SELECT domain_id FROM node_domains WHERE node_id=?", (nid,))]
                            new_doms = body.get("domains", [])
                            if not isinstance(new_doms, list):
                                return self._send_json(400, {"error": "domains must be a list"})
                            conn.execute("DELETE FROM node_domains WHERE node_id=?", (nid,))
                            for d in new_doms:
                                if d:
                                    conn.execute("INSERT OR IGNORE INTO node_domains (node_id, domain_id) VALUES (?, ?)", (nid, d))
                            log_action(conn, "domains_edit", "node", nid,
                                       {"domains": before}, {"domains": new_doms})
                            conn.commit()
                    finally:
                        conn.close()
                return self._send_json(200, {"ok": True})

            m = re.match(r"^/api/state/edge/(\d+)/confirm$", self.path)
            if m:
                eid = int(m.group(1))
                with _db_lock:
                    conn = get_db()
                    try:
                        ok = conn.execute("SELECT 1 FROM edges WHERE id=?", (eid,)).fetchone()
                        if not ok:
                            return self._send_json(404, {"error": f"edge {eid} not found"})
                        set_edge_confirmation(conn, eid, body.get("status"))
                    finally:
                        conn.close()
                return self._send_json(200, {"ok": True})

            m = re.match(r"^/api/state/question/([^/]+)/answer$", self.path)
            if m:
                qid = unquote(m.group(1))
                with _db_lock:
                    conn = get_db()
                    try:
                        ok = conn.execute("SELECT 1 FROM nodes WHERE id=? AND type='question'", (qid,)).fetchone()
                        if not ok:
                            return self._send_json(404, {"error": f"question {qid} not found"})
                        set_answer(conn, qid, body.get("text", ""))
                    finally:
                        conn.close()
                return self._send_json(200, {"ok": True})

            return self._send_json(404, {"error": "unknown state endpoint"})

        # ── Bulk extract concepts/questions/comments from pasted text ──
        if self.path == "/api/extract":
            body = self._read_json_body()
            if body is None:
                return self._send_json(400, {"error": "bad JSON"})
            text = (body.get("text") or "").strip()
            if not text:
                return self._send_json(400, {"error": "text required"})
            if len(text) > 20000:
                return self._send_json(400, {"error": "text too long (>20k chars)"})
            try:
                with _db_lock:
                    conn = get_db()
                    try:
                        result = extract_from_text(conn, text)
                    finally:
                        conn.close()
                return self._send_json(200, result)
            except Exception as e:
                return self._send_json(500, {"error": f"{type(e).__name__}: {e}"})

        # ── Merge node ──
        m = re.match(r"^/api/nodes/([^/]+)/merge-into$", self.path)
        if m:
            source_id = unquote(m.group(1))
            body = self._read_json_body() or {}
            target_id = body.get("target_id")
            if not target_id:
                return self._send_json(400, {"error": "target_id required"})
            try:
                with _db_lock:
                    conn = get_db()
                    try:
                        result = merge_node_into(conn, source_id, target_id)
                    finally:
                        conn.close()
                return self._send_json(200, {"ok": True, "result": result})
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})

        # ── User node creation ──
        if self.path == "/api/nodes/create":
            body = self._read_json_body()
            if body is None:
                return self._send_json(400, {"error": "bad JSON"})
            try:
                with _db_lock:
                    conn = get_db()
                    try:
                        nid = create_user_node(
                            conn,
                            body.get("type", "concept"),
                            body.get("label", ""),
                            body.get("detail"),
                            body.get("weight"),
                            body.get("domains"),
                            subtype=body.get("subtype"),
                            author=body.get("author"),
                            year=body.get("year"),
                            doi=body.get("doi"),
                            venue=body.get("venue"),
                        )
                        # Return the full new node so frontend can splice it in
                        row = conn.execute("""
                            SELECT id, type, subtype, label, detail, weight, is_data_confirmed,
                                   author, year, doi, venue
                            FROM nodes WHERE id=?
                        """, (nid,)).fetchone()
                        node = {"id": row[0], "type": row[1], "label": row[3]}
                        if row[2]: node["subtype"] = row[2]
                        if row[4]: node["detail"] = row[4]
                        if row[5]: node["weight"] = row[5]
                        if row[6]: node["confirmed"] = True
                        if row[7]: node["author"] = row[7]
                        if row[8]: node["year"] = row[8]
                        if row[9]: node["doi"] = row[9]
                        if row[10]: node["venue"] = row[10]
                        doms = [r[0] for r in conn.execute(
                            "SELECT domain_id FROM node_domains WHERE node_id=?", (nid,))]
                        if doms: node["domains"] = doms
                        return self._send_json(200, {"ok": True, "node": node})
                    finally:
                        conn.close()
            except ValueError as e:
                return self._send_json(400, {"error": str(e)})

        # ── User edge creation/deletion ──
        if self.path == "/api/edges/create":
            body = self._read_json_body()
            if body is None:
                return self._send_json(400, {"error": "bad JSON"})
            src = body.get("source"); tgt = body.get("target")
            etype = (body.get("type") or "relates_to").strip()
            label = (body.get("label") or "").strip() or None
            if not src or not tgt:
                return self._send_json(400, {"error": "source and target required"})
            if src == tgt:
                return self._send_json(400, {"error": "source == target"})
            with _db_lock:
                conn = get_db()
                try:
                    res = create_user_edge(conn, src, tgt, etype, label)
                    # return the full new edge so frontend can splice it in
                    row = conn.execute("SELECT id, source_node_id, target_node_id, edge_type, label, is_data_confirmed FROM edges WHERE id=?", (res["id"],)).fetchone()
                    edge = {"id": row[0], "source": row[1], "target": row[2], "type": row[3]}
                    if row[4]: edge["label"] = row[4]
                    if row[5]: edge["confirmed"] = True
                    return self._send_json(200, {"ok": True, "edge": edge, "duplicate": res["duplicate"]})
                except ValueError as e:
                    return self._send_json(400, {"error": str(e)})
                finally:
                    conn.close()

        m = re.match(r"^/api/edges/(\d+)/delete$", self.path)
        if m:
            eid = int(m.group(1))
            with _db_lock:
                conn = get_db()
                try:
                    ok = delete_user_edge(conn, eid)
                    return self._send_json(200 if ok else 404, {"ok": ok})
                finally:
                    conn.close()

        if self.path != "/api/explain":
            self.send_error(404); return
        if not GENAI_AVAILABLE:
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"Agent not ready: {GENAI_ERROR or 'missing GEMINI_API_KEY'}".encode("utf-8"))
            return

        length = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(length))
        except Exception:
            self.send_error(400, "bad JSON"); return
        node_id = req.get("node_id")
        question = req.get("question", "")
        if not node_id:
            self.send_error(400, "missing node_id"); return

        brain = load_brain()
        corpus = load_corpus()
        ctx = build_context(brain, corpus, node_id, question)
        if ctx is None:
            self.send_error(404, "node not found"); return
        system_instruction, user_q = ctx

        # Fetch prior conversation history for this node + save user msg now
        with _db_lock:
            conn = get_db()
            try:
                history = conn.execute("""
                    SELECT role, content FROM agent_messages
                    WHERE node_id=? ORDER BY id ASC
                """, (node_id,)).fetchall()
                conn.execute("""
                    INSERT INTO agent_messages (node_id, role, content)
                    VALUES (?, 'user', ?)
                """, (node_id, user_q))
                conn.commit()
            finally:
                conn.close()

        # Multi-turn contents
        contents = []
        for role, content in history:
            contents.append({
                "role": "user" if role == "user" else "model",
                "parts": [{"text": content}],
            })
        contents.append({"role": "user", "parts": [{"text": user_q}]})

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        from google.genai import types as genai_types
        assembled = []
        try:
            for chunk in CLIENT.models.generate_content_stream(
                model=MODEL_NAME,
                contents=contents,
                config=genai_types.GenerateContentConfig(
                    system_instruction=system_instruction,
                ),
            ):
                if chunk.text:
                    assembled.append(chunk.text)
                    self.wfile.write(chunk.text.encode("utf-8"))
                    self.wfile.flush()
        except BrokenPipeError:
            pass
        except Exception as e:
            err = f"\n\n[ERROR] {type(e).__name__}: {e}"
            assembled.append(err)
            try:
                self.wfile.write(err.encode())
            except Exception:
                pass
        full = "".join(assembled).strip()
        if full:
            with _db_lock:
                conn = get_db()
                try:
                    conn.execute("""
                        INSERT INTO agent_messages (node_id, role, content)
                        VALUES (?, 'assistant', ?)
                    """, (node_id, full))
                    conn.commit()
                finally:
                    conn.close()


def main():
    port = int(os.environ.get("BRAIN_PORT", 8765))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"🧠 Second Brain")
    print(f"   url:    http://127.0.0.1:{port}/brain.html")
    print(f"   db:     {DB_PATH}")
    if _loaded_env:
        print(f"   env:    {_loaded_env}")
    if GENAI_AVAILABLE:
        print(f"   agent:  ✓ {MODEL_NAME}")
    else:
        print(f"   agent:  ✗ {GENAI_ERROR or 'missing GEMINI_API_KEY'}")
    print(f"   stop:   Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 stopped")


if __name__ == "__main__":
    main()
