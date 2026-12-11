#!/bin/bash
# Double-click this file in Finder to launch the PVS6 Local Dashboard.
cd "$(dirname "$0")"
echo "Starting PVS6 Local Dashboard…"
echo "It will open in your browser at http://127.0.0.1:8765"
echo "Keep this window open while you use it. Close the window (or press Ctrl+C) to stop."
sleep 1
open "http://127.0.0.1:8765" &
exec python3 server.py
