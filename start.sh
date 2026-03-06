#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

# Check Python
if ! command -v python3 &>/dev/null; then
    echo "Error: python3 not found"
    exit 1
fi

# Install dependencies if needed
python3 -c "import flask, requests" 2>/dev/null || {
    echo "Installing dependencies..."
    pip3 install flask requests
}

echo "Starting PaperScreen on http://localhost:5555"
python3 app.py
