#!/usr/bin/env bash
# Second Brain — one-step setup.
# Builds a working demo database from the bundled English example data,
# so you can `./serve.sh` and see the graph immediately.
set -e
cd "$(dirname "$0")"

# 1. Virtual env + dependencies (created once).
if [ ! -d .venv ]; then
    echo "📦 Creating .venv and installing dependencies…"
    python3 -m venv .venv
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r requirements.txt
fi
PY=.venv/bin/python

# 2. Seed corpus.json from the example, unless you already have your own.
if [ ! -f corpus.json ]; then
    cp example/corpus.json corpus.json
    echo "🌱 Seeded corpus.json from example/ (replace it later with your own data)."
fi

# 3. Build the graph and load it into SQLite.
$PY init_db.py
$PY build_brain.py
$PY ingest.py

echo ""
echo "✅ Done. Start the app with:"
echo "     ./serve.sh"
echo "   then open http://localhost:8765/brain.html"
