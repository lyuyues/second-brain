#!/usr/bin/env bash
# Second Brain — serve static files + the optional Gemini assistant.
set -e
cd "$(dirname "$0")"
PORT=8765
URL="http://localhost:${PORT}/brain.html"

# Local venv (created on first run).
if [ ! -d .venv ]; then
    echo "📦 First run: creating .venv and installing dependencies…"
    python3 -m venv .venv
    .venv/bin/pip install -q --upgrade pip
    .venv/bin/pip install -q -r requirements.txt
fi

# Open the browser shortly after the server starts (macOS `open`; ignore elsewhere).
( sleep 0.6 && command -v open >/dev/null && open "$URL" ) &
echo "Serving on $URL  (Ctrl-C to stop)"
exec .venv/bin/python server.py
