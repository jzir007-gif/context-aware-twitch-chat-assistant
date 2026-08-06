#!/bin/zsh
set -e

PROJECT_DIR="${0:A:h}"
cd "$PROJECT_DIR"

echo "Twitch bot setup"
echo "================"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is required. Install it, then double-click this file again."
  read -k 1 "?Press any key to close."
  exit 1
fi

if ! command -v codex >/dev/null 2>&1; then
  echo "Codex CLI is required. Install Codex CLI, then double-click this file again."
  read -k 1 "?Press any key to close."
  exit 1
fi

if [ ! -x ".venv/bin/python" ]; then
  echo "Creating the bot's private Python environment..."
  python3 -m venv .venv
fi

echo "Installing or updating required packages..."
if ! .venv/bin/python -m pip install --quiet --upgrade pip; then
  echo "Could not update pip. Check your internet connection."
  read -k 1 "?Press any key to close."
  exit 1
fi

if ! .venv/bin/python -m pip install --quiet -r requirements.txt; then
  echo "Package setup failed. On macOS, PyAudio may require: brew install portaudio"
  echo "Run that once, then double-click Setup and Test again."
  read -k 1 "?Press any key to close."
  exit 1
fi

if ! codex login status 2>&1 | grep -qi "logged in using chatgpt"; then
  echo "Codex is not signed in with ChatGPT. Opening the supported login flow..."
  codex login
fi

echo "Running the authentication and configuration doctor..."
.venv/bin/python ./bot ai doctor

echo "Running deterministic tests (no Twitch messages are sent)..."
PYTHONPYCACHEPREFIX="$PROJECT_DIR/logs/setup_pycache" .venv/bin/python -m unittest discover -s . -p 'test_*.py' -v

echo "Checking direct stream audio, public-chat fallback, browser profile, and local transcription model..."
.venv/bin/python ./preflight.py

touch .setup_complete
echo
echo "Setup and tests passed. You can now double-click Launch Twitch Bot.command."
read -k 1 "?Press any key to close."
