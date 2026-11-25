#!/usr/bin/env python3
"""
Layer 2: read the Zotero SQLite DB directly and extract highlights + annotations + metadata for **all** items.
Supersedes Layer 1 (extract_corpus.py), which only looks at the daily reading_log files.

Output: corpus.json (same structure), plus corpus_zotero_meta.json (extra info such as author/year/type).
"""
import json
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ZOTERO_DB    = Path.home() / "Zotero" / "zotero.sqlite"
ZOTERO_CACHE = Path.home() / "Zotero" / "cache" / "library"
TEMP_DB      = Path("/tmp/zotero_brain_copy.sqlite")
BRAIN_DIR    = Path(__file__).resolve().parent
SCREENSHOTS_DIR = BRAIN_DIR / "screenshots"
SCREENSHOTS_DIR.mkdir(exist_ok=True)
OUT          = BRAIN_DIR / "corpus.json"

ANNOTATION_TYPES = {1: "highlight", 2: "note", 3: "image", 4: "ink", 5: "underline", 6: "text"}

# Zotero tags to suppress (noise / sync integrations / meaningless)
SKIP_TAGS = {"notion"}


def copy_db():
    if not ZOTERO_DB.exists():
        print(f"❌ Zotero DB not found at {ZOTERO_DB}", file=sys.stderr)
        sys.exit(1)
    shutil.copy2(ZOTERO_DB, TEMP_DB)
    return TEMP_DB


def fetch_all(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # All annotations across the lifetime of the library (all types: highlight/underline/text/note/image/ink)
    rows = conn.execute("""
        SELECT
            ia.type,
            ia.text,
            ia.comment,
            ia.pageLabel,
            ia.color,
            ai.dateModified,
            ai.key as annotation_key,
            COALESCE(
                (SELECT idv.value FROM itemData id
                 JOIN itemDataValues idv ON id.valueID = idv.valueID
                 JOIN fields f ON id.fieldID = f.fieldID
                 WHERE id.itemID = iatt.parentItemID AND f.fieldName = 'title'),
                (SELECT idv.value FROM itemData id
                 JOIN itemDataValues idv ON id.valueID = idv.valueID
                 JOIN fields f ON id.fieldID = f.fieldID
                 WHERE id.itemID = ia.parentItemID AND f.fieldName = 'title'),
                'Unknown'
            ) as book_title,
            iatt.parentItemID as parent_item_id,
            (SELECT it.typeName FROM itemTypes it JOIN items i ON i.itemTypeID = it.itemTypeID
             WHERE i.itemID = iatt.parentItemID) as item_type
        FROM itemAnnotations ia
        JOIN items ai ON ia.itemID = ai.itemID
        LEFT JOIN itemAttachments iatt ON ia.parentItemID = iatt.itemID
        WHERE ia.itemID NOT IN (SELECT itemID FROM deletedItems)
        ORDER BY ai.dateModified ASC
    """).fetchall()

    # Standalone notes from itemNotes table
    note_rows = conn.execute("""
        SELECT
            n.note,
            n.title,
            i.dateModified,
            i.key as note_key,
            COALESCE(
                (SELECT idv.value FROM itemData id
                 JOIN itemDataValues idv ON id.valueID = idv.valueID
                 JOIN fields f ON id.fieldID = f.fieldID
                 WHERE id.itemID = n.parentItemID AND f.fieldName = 'title'),
                n.title,
                'Standalone Note'
            ) as parent_title,
            n.parentItemID
        FROM itemNotes n
        JOIN items i ON n.itemID = i.itemID
        WHERE n.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND n.note IS NOT NULL AND n.note != ''
          AND n.note NOT LIKE '%readingTime%'
        ORDER BY i.dateModified ASC
    """).fetchall()

    # For meta: author, year, tags per parent_item_id
    parent_ids = {r["parent_item_id"] for r in rows if r["parent_item_id"]}
    meta = {}
    tags_by_item = {}
    if parent_ids:
        placeholders = ",".join("?" * len(parent_ids))
        tag_rows = conn.execute(f"""
            SELECT it.itemID, t.name
            FROM itemTags it
            JOIN tags t ON it.tagID = t.tagID
            WHERE it.itemID IN ({placeholders})
            ORDER BY it.itemID, t.name
        """, list(parent_ids)).fetchall()
        for r in tag_rows:
            tag_name = r[1]
            if tag_name in SKIP_TAGS:
                continue
            tags_by_item.setdefault(r[0], []).append(tag_name)
    if parent_ids:
        placeholders = ",".join("?" * len(parent_ids))
        # author (first creator)
        creators = conn.execute(f"""
            SELECT ic.itemID, c.lastName, c.firstName, ic.orderIndex
            FROM itemCreators ic
            JOIN creators c ON ic.creatorID = c.creatorID
            WHERE ic.itemID IN ({placeholders})
            ORDER BY ic.itemID, ic.orderIndex
        """, list(parent_ids)).fetchall()
        for c in creators:
            iid = c["itemID"]
            if iid not in meta:
                meta[iid] = {"author": None, "year": None}
            if not meta[iid]["author"]:
                meta[iid]["author"] = (c["lastName"] or "") + (f", {c['firstName']}" if c["firstName"] else "")

        # date / year / DOI / venue
        fields_to_get = conn.execute(f"""
            SELECT id.itemID, f.fieldName, idv.value
            FROM itemData id
            JOIN itemDataValues idv ON id.valueID = idv.valueID
            JOIN fields f ON id.fieldID = f.fieldID
            WHERE f.fieldName IN ('date', 'DOI', 'publicationTitle', 'url')
              AND id.itemID IN ({placeholders})
        """, list(parent_ids)).fetchall()
        import re
        for r in fields_to_get:
            iid = r["itemID"]
            fname = r["fieldName"]
            value = r["value"]
            if iid not in meta:
                meta[iid] = {"author": None, "year": None, "doi": None, "venue": None, "url": None}
            if fname == "date":
                m = re.search(r"\b(19|20)\d{2}\b", str(value or ""))
                if m and not meta[iid].get("year"):
                    meta[iid]["year"] = m.group(0)
            elif fname == "DOI" and value:
                meta[iid]["doi"] = value.strip()
            elif fname == "publicationTitle" and value:
                meta[iid]["venue"] = value.strip()
            elif fname == "url" and value:
                # Some papers have DOI embedded in URL
                m = re.search(r"(10\.\d{4,}/[\w./\-]+)", str(value))
                if m and not meta[iid].get("doi"):
                    meta[iid]["doi"] = m.group(1)

    conn.close()
    return rows, meta, tags_by_item, note_rows


def copy_image_for_annotation(annotation_key):
    """Copy PNG from Zotero cache to brain/screenshots/. Return relative path or None."""
    src = ZOTERO_CACHE / f"{annotation_key}.png"
    if not src.exists():
        return None
    dst = SCREENSHOTS_DIR / f"{annotation_key}.png"
    if not dst.exists():
        try:
            shutil.copy2(src, dst)
        except Exception:
            return None
    return f"screenshots/{annotation_key}.png"


def strip_html(s):
    if not s: return ''
    return re.sub(r'<[^>]+>', '', s).strip()


def main():
    print(f"📖 Layer 2: full Zotero DB sweep")
    db_path = copy_db()
    rows, meta, tags_by_item, note_rows = fetch_all(db_path)
    print(f"   Read {len(rows)} annotations across the whole library")

    # Group by book title (this is how brain.py downstream wants it)
    by_title = defaultdict(lambda: {
        "title": None, "highlights": [], "comments_only": [],
        "parent_item_id": None, "item_type": None,
    })
    images_copied = 0
    notes_added = 0
    for r in rows:
        title = r["book_title"] or "Unknown"
        bucket = by_title[title[:60]]
        bucket["title"] = title
        bucket["parent_item_id"] = r["parent_item_id"]
        bucket["item_type"] = r["item_type"]
        text = (r["text"] or "").replace("\n", " ").strip()
        comment = (r["comment"] or "").strip() or None
        page_lbl = r["pageLabel"]
        try:
            page = int(re.sub(r"[^\d]", "", str(page_lbl))) if page_lbl else 0
        except Exception:
            page = 0
        ann_type = ANNOTATION_TYPES.get(r["type"], "other")

        # Image / ink annotations: copy PNG
        image_path = None
        if r["type"] in (3, 4):  # image, ink
            image_path = copy_image_for_annotation(r["annotation_key"])
            if image_path: images_copied += 1

        if text or image_path:
            entry = {"page": page, "text": text or "", "type": ann_type}
            if comment: entry["reader_comment"] = comment
            if image_path: entry["image_path"] = image_path
            bucket["highlights"].append(entry)
        elif comment:
            bucket["comments_only"].append({"page": page, "comment": comment, "type": ann_type})

    # Standalone notes — attach to their parent source
    for nr in note_rows:
        parent_id = nr["parentItemID"]
        if not parent_id: continue
        # Find which book this note belongs to (by parent_item_id match)
        for bucket in by_title.values():
            if bucket.get("parent_item_id") == parent_id:
                content = strip_html(nr["note"])
                if not content: break
                bucket["highlights"].append({
                    "page": 0,
                    "text": content[:3000],
                    "type": "standalone_note",
                    "is_standalone_note": True,
                })
                notes_added += 1
                break

    print(f"   copied {images_copied} images, added {notes_added} standalone notes")

    # Aggregate to corpus format
    aggregated = []
    for key, data in by_title.items():
        # Move comments_only into highlights with synthetic text
        highlights = list(data["highlights"])
        for c in data["comments_only"]:
            highlights.append({
                "page": c["page"], "text": "[Image/annotation]",
                "type": c["type"], "reader_comment": c["comment"],
            })
        # Sort by page, then dedupe by (page, first 30 chars)
        highlights.sort(key=lambda h: (h["page"], h["text"][:30]))
        seen = set()
        deduped = []
        for h in highlights:
            sig = (h["page"], h["text"][:30])
            if sig in seen:
                continue
            seen.add(sig)
            deduped.append(h)
        m = meta.get(data["parent_item_id"], {})
        item_tags = tags_by_item.get(data["parent_item_id"], [])
        aggregated.append({
            "title": data["title"],
            "highlights_count": len(deduped),
            "highlights": deduped,
            "appears_in": ["zotero_db"],
            "item_type": data["item_type"],
            "author": m.get("author"),
            "year": m.get("year"),
            "doi": m.get("doi"),
            "venue": m.get("venue"),
            "url": m.get("url"),
            "tags": item_tags,
        })
    aggregated.sort(key=lambda s: -s["highlights_count"])

    # Corpus is Zotero-only in the standalone tool. (build_brain.py also accepts an
    # optional "reading_notes" array if you write your own extractor that emits one.)
    reading_notes = []

    out = {
        "stats": {
            "source": "zotero_full_db",
            "generated": datetime.now().isoformat(),
            "total_annotations_in_db": len(rows),
            "aggregated_sources": len(aggregated),
            "total_highlights": sum(s["highlights_count"] for s in aggregated),
            "reader_comments": sum(1 for s in aggregated for h in s["highlights"] if h.get("reader_comment")),
            "reading_notes": len(reading_notes),
        },
        "sources": aggregated,
        "reading_notes": reading_notes,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ {OUT}")
    print(f"   {out['stats']}")
    TEMP_DB.unlink(missing_ok=True)


if __name__ == "__main__":
    import re
    main()
