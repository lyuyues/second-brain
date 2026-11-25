# Second Brain · 第二大脑

A 3D force-directed concept map that weaves your **Zotero highlights, notes, and
annotations** into a graph you can think with. Books and papers become source
nodes; the ideas you keep returning to become concept nodes; you (and, optionally,
an AI assistant) draw the edges between them.

The premise: **only the parts you've actually engaged with become "real."** The
tool can suggest concepts and connections, but they stay dashed and translucent
until you confirm them. What you've confirmed is the topology of your own thinking.

![Concept map built from the bundled example data: projects (red), concepts (blue), sources (green/grey), highlights (beige) and open questions (orange), with the links between concepts](docs/graph.png)

*The example graph: concepts like **Dual-process thinking**, **Cognitive bias** and **Externalizing thought** are linked to each other, to the readings they come from, and to the projects they feed.*

> Your reading data never leaves your machine. The repo ships only the code and a
> small **English example dataset** — your real corpus, graph, database, and
> screenshots are all git-ignored (see [Privacy](#privacy)).

## Quickstart (with the example data)

```bash
git clone <repo-url> second-brain
cd second-brain
./setup.sh      # creates a venv, builds a demo brain.db from the example data
./serve.sh      # serves http://localhost:8765/brain.html
```

`setup.sh` seeds `corpus.json` from [`example/corpus.json`](example/corpus.json) —
four well-known works (Kahneman, Norman, *Attention Is All You Need*, Bush's *As We
May Think*) wired into a small graph of concepts, projects, and Socratic questions —
so you have something to click around in before importing your own library.

## How it works

```
Zotero / your notes ──▶ corpus.json ──▶ build_brain.py ──▶ brain.json ──▶ ingest.py ──▶ brain.db ──▶ server.py + brain.html
   (extract_zotero_full.py)            (+ curation.json)                                   (SQLite = source of record)
```

- **`extract_zotero_full.py`** reads your local Zotero SQLite DB and exports every
  highlight, note, annotation image, and item's metadata/tags to `corpus.json`.
- **`build_brain.py`** turns that corpus into nodes + edges (`brain.json`). Sources
  are automatic; **concepts, projects, domains, and their edges are curated by hand**
  in a config file (see [Curating your map](#curating-your-map)).
- **`init_db.py` / `ingest.py`** load everything into `brain.db`. The database is the
  source of record; the UI is replaceable. Re-ingesting never touches the choices
  you've made (confirmations, notes, renames, answers).
- **`server.py`** serves the page and exposes an optional Gemini-backed assistant.

### Confirm / explore (the B + D model)

- **B mode** — the AI proposes concepts, sources, and connections from your reading.
  They appear as 🟡 *pending* (dashed, translucent). You ✓ confirm or ✗ reject each.
- **D mode** — the AI poses Socratic questions (orange nodes). When you answer one,
  your answer becomes a real node.
- Toggle **"confirmed only"** to see just the graph you've actually built.

### Node and edge types

| Node | meaning | | Edge | meaning |
|---|---|---|---|---|
| 🔴 project | your anchors | | `cites` | highlight → source |
| 🔵 concept | an idea | | `instantiates` | source/highlight → concept |
| 🟢 paper / 🩵 book | a source | | `relates_to` | concept → project |
| 🟡 highlight | a featured excerpt | | `echoes` | concept ↔ concept |
| 🟠 question | a Socratic prompt | | `contradicts` / `extends` | concept ↔ concept |
| | | | `answers` | question → concept |

## Bring your own data

1. Install [Zotero](https://www.zotero.org/) and highlight/annotate your PDFs.
   (Comments you write on a highlight become "reader notes" and are treated as
   things you actively engaged with.)
2. Quit Zotero, then run the extractor:
   ```bash
   .venv/bin/python extract_zotero_full.py
   ```
   This overwrites `corpus.json` with your library and copies annotation images
   into `screenshots/`.
3. Rebuild:
   ```bash
   .venv/bin/python build_brain.py && .venv/bin/python ingest.py
   ```

Not a Zotero user? `corpus.json` is just JSON — any extractor that emits the same
shape (`sources[]` with `highlights[]`, optional `reading_notes[]`) will work. See
`example/corpus.json` for the schema.

## Curating your map

Concepts, projects, domains, and the edges between them live in **`curation.json`**.
The repo ships `curation.example.json`; `build_brain.py` uses `curation.json` if it
exists, otherwise the example.

```bash
cp curation.example.json curation.json   # your private copy (git-ignored)
# edit curation.json: add projects, concepts, domains, and edges
.venv/bin/python build_brain.py
```

Each section is documented inline in `curation.example.json` (projects, domains,
`domain_by_source_key`, keyword inference, concepts, edges, and Socratic questions).

## Optional: the AI assistant

The "Ask" button and paste-extraction use Google's Gemini. They're optional — the
graph works fully without them. To enable:

```bash
echo "GEMINI_API_KEY=your-key-here" > .env   # .env is git-ignored
# optional: GEMINI_MODEL=gemini-2.0-flash-exp
```

To give the assistant context about you and your projects, drop a `profile.txt`
next to `server.py` (also git-ignored).

## Persistence

Your confirmations, answers, notes, and renames are written to `brain.db` via the
server, and mirrored in browser `localStorage` so the UI stays responsive. Rebuilding
the content from a fresh corpus never overwrites them.

## Privacy

`.gitignore` keeps everything personal out of the repo: `corpus.json`, `brain.json`,
`brain.db`, `concepts/`, `screenshots/`, your `curation.json`, `profile.txt`, and any
`.env`. Only code and the example dataset are tracked. Double-check with
`git status` before your first push.

## License

No license yet — all rights reserved by default. (You're welcome to read and learn
from the code; ask before reusing.)
