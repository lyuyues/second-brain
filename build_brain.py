#!/usr/bin/env python3
"""
build_brain.py — corpus.json → brain.json

Turns your extracted reading corpus into the node + edge graph the UI renders.

What is automatic vs. curated:
1. Every source in the corpus becomes a `source` node.
2. Every highlight that carries your own comment becomes a featured `highlight`
   node (confirmed — it is something you actively engaged with).
3. Concepts, projects, domains and the edges between them are *curated by hand*
   in a config file: `curation.json` (yours, gitignored) if present, otherwise
   `curation.example.json` (the shipped sample). Edit that file to grow your map.

Run:  python3 build_brain.py
"""
import json
import re
from pathlib import Path
from collections import Counter

BRAIN_DIR = Path(__file__).resolve().parent
CORPUS = BRAIN_DIR / "corpus.json"
OUT = BRAIN_DIR / "brain.json"

# ── Curation config: your private curation.json, else the shipped example ──
_CONFIG_PATH = BRAIN_DIR / "curation.json"
if not _CONFIG_PATH.exists():
    _CONFIG_PATH = BRAIN_DIR / "curation.example.json"
CFG = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))

PROJECTS                  = CFG.get("projects", [])
DOMAINS                   = CFG.get("domains", [])
DOMAIN_BY_SOURCE_KEY      = CFG.get("domain_by_source_key", {})
DOMAIN_KEYWORD_INFERENCE  = CFG.get("domain_keyword_inference", [])   # [[keywords...], [domains...]]
CONCEPT_DOMAINS           = CFG.get("concept_domains", {})
SOURCE_ID_OVERRIDE        = CFG.get("source_id_override", {})
CONCEPTS                  = CFG.get("concepts", [])
EDGES                     = CFG.get("edges", [])                      # [from, to, type, label?, confirmed?]
QUESTIONS                 = CFG.get("questions", [])
QUESTION_LINKS            = CFG.get("question_links", [])             # [question_id, target_id, type?]
MIN_HIGHLIGHTS_NO_COMMENT = CFG.get("settings", {}).get("min_highlights_no_comment", 15)


def short_title(t):
    """Trim noisy '(... Z-Library ...)' and '= subtitle' suffixes, cap length."""
    t = re.sub(r"\s*\([^)]*z-?library[^)]*\)", "", t or "", flags=re.I)
    t = re.sub(r"\s*=\s*.*$", "", t)
    return t.strip()[:60]


def source_kind(title, item_type=None):
    """Classify a source as 'paper' or 'book'. Prefers the Zotero item type."""
    if item_type:
        paper_types = {"journalArticle", "conferencePaper", "preprint", "thesis",
                       "report", "magazineArticle", "newspaperArticle"}
        if item_type in paper_types:
            return "paper"
        if item_type in {"book", "bookSection"}:
            return "book"
    return "paper"


def source_id(title):
    """Stable node ID for a source. Honors source_id_override, else slugifies."""
    for key, sid in SOURCE_ID_OVERRIDE.items():
        if key in title:
            return f"source:{sid}"
    slug = re.sub(r"[^\w\u4e00-\u9fff]+", "-", (title or "").lower())[:40].strip("-")
    return f"source:{slug or 'untitled'}"


def domains_for_source(title):
    """Look up domains by explicit mapping first, then keyword inference."""
    for key, doms in DOMAIN_BY_SOURCE_KEY.items():
        if key in title:
            return list(doms)
    title_lower = (title or "").lower()
    inferred = set()
    for keywords, doms in DOMAIN_KEYWORD_INFERENCE:
        if any(k.lower() in title_lower for k in keywords):
            inferred.update(doms)
    return sorted(inferred)


def build():
    corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
    nodes = []
    links = []

    # Projects — always-confirmed anchors
    nodes.extend(PROJECTS)

    # A source earns a place in the graph if (any of):
    #   it has a reader comment, OR has >= MIN highlights,
    #   OR is referenced by a curated edge, OR is in source_id_override.
    must_include_sids = {e[0] for e in EDGES if str(e[0]).startswith("source:")} | \
                        {e[1] for e in EDGES if str(e[1]).startswith("source:")}

    filtered_sources = []
    skipped = 0
    for s in corpus.get("sources", []):
        title = s["title"]
        sid = source_id(title)
        has_comment = any(h.get("reader_comment") for h in s.get("highlights", []))
        is_override = any(k in title for k in SOURCE_ID_OVERRIDE.keys())
        is_referenced = sid in must_include_sids
        if (has_comment or s.get("highlights_count", 0) >= MIN_HIGHLIGHTS_NO_COMMENT
                or is_override or is_referenced):
            filtered_sources.append(s)
        else:
            skipped += 1
    if skipped:
        print(f"   skipped {skipped} low-signal sources (kept {len(filtered_sources)})")

    reader_highlight_nodes = []
    for s in filtered_sources:
        title = s["title"]
        sid = source_id(title)
        kind = source_kind(title, s.get("item_type"))
        all_h = s.get("highlights", [])
        # Prioritize highlights you commented on, then fill up to 10 for the sidebar.
        commented = [h for h in all_h if h.get("reader_comment")]
        other = [h for h in all_h if not h.get("reader_comment")]
        sample = commented + other[:max(0, 10 - len(commented))]

        count = s.get("highlights_count", len(all_h))
        meta_parts = [kind, f"{count} highlights"]
        if s.get("author"): meta_parts.append(f"by {s['author']}")
        if s.get("year"):   meta_parts.append(str(s["year"]))

        nodes.append({
            "id": sid,
            "type": "source",
            "subtype": kind,
            "label": short_title(title),
            "highlights_count": count,
            "detail": " · ".join(meta_parts),
            "author": s.get("author"),
            "year": s.get("year"),
            "doi": s.get("doi"),
            "venue": s.get("venue"),
            "domains": domains_for_source(title),
            "highlights": [
                {"page": h.get("page"), "text": (h.get("text") or "")[:300],
                 "reader_comment": h.get("reader_comment")}
                for h in sample
            ],
        })

        # Each commented highlight → its own confirmed featured node
        for i, h in enumerate(commented):
            hid = f"highlight:{sid.split(':')[1]}:p{h.get('page')}-{i}"
            reader_highlight_nodes.append({
                "id": hid,
                "type": "highlight",
                "label": (h.get("reader_comment") or h.get("text") or "")[:48],
                "page": h.get("page"),
                "detail": h.get("text"),
                "reader_comment": h.get("reader_comment"),
                "confirmed": True,   # you engaged with it → a real node
            })
            links.append({"source": hid, "target": sid, "type": "cites", "confirmed": True})

    nodes.extend(reader_highlight_nodes)

    # Concepts (with domain tags from concept_domains)
    for c in CONCEPTS:
        nodes.append({**c, "type": "concept", "domains": CONCEPT_DOMAINS.get(c["id"], [])})

    # Curated edges
    for e in EDGES:
        edge = {"source": e[0], "target": e[1], "type": e[2]}
        if len(e) > 3 and e[3]:
            edge["label"] = e[3]
        if len(e) > 4:
            edge["confirmed"] = e[4]
        links.append(edge)

    # Reading notes → extra paper-source nodes (optional; some extractors emit these)
    seen_paper_ids = {n["id"] for n in nodes if n.get("subtype") == "paper"}
    for note in corpus.get("reading_notes", []):
        if "summaries" in note.get("file", ""):
            continue
        nid_base = re.sub(r"\.md$", "", note.get("file") or note.get("title", "")).lower()
        nid_base = re.sub(r"[^\w-]+", "-", nid_base)[:40]
        nid = f"source:{nid_base}"
        if nid in seen_paper_ids:
            continue
        nodes.append({
            "id": nid,
            "type": "source",
            "subtype": "paper",
            "label": note.get("title", "untitled")[:50],
            "detail": (note.get("summary") or "Reading note")[:300],
            "doi": note.get("doi"),
            "domains": [],
        })
        for proj, text in (note.get("project_relations") or {}).items():
            pid = f"project:{proj}"
            if any(n["id"] == pid for n in nodes):
                links.append({"source": nid, "target": pid, "type": "relates_to",
                              "label": (text or "")[:40].replace("\n", " ")})

    # Validate: drop edges whose endpoints don't exist
    node_ids = {n["id"] for n in nodes}
    valid_links = [l for l in links if l["source"] in node_ids and l["target"] in node_ids]
    dropped = len(links) - len(valid_links)
    if dropped:
        print(f"⚠ Dropped {dropped} links with missing endpoints")

    # D-mode (Socratic) questions, from config
    questions = [{**q, "type": "question"} for q in QUESTIONS]
    nodes.extend(questions)
    q_ids = {q["id"] for q in questions}
    node_ids |= q_ids
    for ql in QUESTION_LINKS:
        src, tgt = ql[0], ql[1]
        typ = ql[2] if len(ql) > 2 else "answers"
        if src in q_ids and tgt in node_ids:
            valid_links.append({"source": src, "target": tgt, "type": typ})

    # Domain stats (only keep domains that actually appear)
    domain_counts = Counter()
    for n in nodes:
        for d in (n.get("domains") or []):
            domain_counts[d] += 1
    active_domains = [{**d} for d in DOMAINS if domain_counts[d["id"]] > 0]
    for d in active_domains:
        d["count"] = domain_counts[d["id"]]

    out = {
        "meta": {
            "version": 3,
            "domains": active_domains,
            "config": _CONFIG_PATH.name,
            "stats": {
                "projects":   sum(1 for n in nodes if n["type"] == "project"),
                "sources":    sum(1 for n in nodes if n["type"] == "source"),
                "concepts":   sum(1 for n in nodes if n["type"] == "concept"),
                "highlights": sum(1 for n in nodes if n["type"] == "highlight"),
                "questions":  sum(1 for n in nodes if n["type"] == "question"),
                "edges":      len(valid_links),
            },
        },
        "nodes": nodes,
        "links": valid_links,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ {OUT}  (curation: {_CONFIG_PATH.name})")
    print(f"  {out['meta']['stats']}")


if __name__ == "__main__":
    build()
