#!/bin/zsh
set -e

PROJECT_DIR="${0:A:h}"
cd "$PROJECT_DIR"

if [ ! -f ".setup_complete" ] || [ ! -x ".venv/bin/python" ] || \
   ! .venv/bin/python -c "import av, faster_whisper, playwright, streamlink" >/dev/null 2>&1; then
  echo "Setup or dependency update required; running it now..."
  "$PROJECT_DIR/Setup and Test.command"
fi

DURATION="${TWITCH_DURATION:-8h}"
export TWITCH_CHANNEL="${TWITCH_CHANNEL:-cinna}"
export TWITCH_CODEX_MODEL="${TWITCH_CODEX_MODEL:-gpt-5.6-sol}"
export TWITCH_CODEX_REASONING_EFFORT="${TWITCH_CODEX_REASONING_EFFORT:-medium}"
export TWITCH_CODEX_MAX_CALLS_PER_HOUR="${TWITCH_CODEX_MAX_CALLS_PER_HOUR:-240}"
export TWITCH_CODEX_MAX_CALLS_PER_SESSION="${TWITCH_CODEX_MAX_CALLS_PER_SESSION:-1500}"
export TWITCH_MIN_SEND_SECONDS="${TWITCH_MIN_SEND_SECONDS:-150}"
export TWITCH_MAX_SEND_SECONDS="${TWITCH_MAX_SEND_SECONDS:-180}"
export TWITCH_MAX_PER_10_MIN="${TWITCH_MAX_PER_10_MIN:-4}"
export TWITCH_MAX_PER_HOUR="${TWITCH_MAX_PER_HOUR:-24}"

echo "Starting context-aware Twitch bot on $TWITCH_CHANNEL for $DURATION"
echo "AI decisions: $TWITCH_CODEX_MODEL with $TWITCH_CODEX_REASONING_EFFORT reasoning (ChatGPT-authenticated Codex CLI)"
echo "Use another Terminal window and run './bot ai stop' for a clean stop."
echo "Keep this Terminal window open. Idle system sleep will be prevented while the bot runs."
echo
set +e
if command -v caffeinate >/dev/null 2>&1; then
  caffeinate -i .venv/bin/python ./bot ai start --duration "$DURATION"
else
  .venv/bin/python ./bot ai start --duration "$DURATION"
fi
STATUS=$?
set -e
if [ "$STATUS" -ne 0 ]; then
  echo
  echo "The bot stopped because of an error (code $STATUS). The details above identify what needs attention."
fi

echo
echo "Bot stopped. Reports are in the logs folder."
read -k 1 "?Press any key to close."
