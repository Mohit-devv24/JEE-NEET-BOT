#!/bin/bash
# Start Bot 3 independently once .env.thirdbot is configured with a rotated BotFather token
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

ENV_FILE="$SCRIPT_DIR/.env.thirdbot"
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

: "${BOT_TOKEN:?BOT_TOKEN is not set. Configure $ENV_FILE first.}"
: "${BOT_USERNAME:?BOT_USERNAME is not set. Configure $ENV_FILE first.}"
: "${PORT:=8082}"

if [ "$BOT_TOKEN" = "REPLACE_WITH_ROTATED_BOTFATHER_TOKEN" ] || [ "$BOT_USERNAME" = "REPLACE_WITH_BOT3_USERNAME" ]; then
    echo "❌ Error: Bot 3 is not configured yet. Edit $ENV_FILE with your rotated BotFather token and username."
    exit 1
fi

export BOT_TOKEN BOT_USERNAME PORT

PYTHON_BIN="$SCRIPT_DIR/.venv/bin/python"
if [ ! -x "$PYTHON_BIN" ]; then
    echo "❌ Error: Virtual environment Python not found at $PYTHON_BIN"
    exit 1
fi

# shellcheck disable=SC1091
source "$SCRIPT_DIR/.venv/bin/activate"

if ! "$PYTHON_BIN" -c "import telebot, requests" 2>&1; then
    echo "❌ Error: Required dependencies (telebot, requests) missing in .venv."
    exit 1
fi

BOT_ID="${BOT_TOKEN%%:*}"
PID_FILE="$SCRIPT_DIR/.pids/bot_${BOT_ID}.pid"
if [ -f "$PID_FILE" ]; then
    EXISTING_PID="$(cat "$PID_FILE" || true)"
    if [ -n "$EXISTING_PID" ] && kill -0 "$EXISTING_PID" 2>&1; then
        echo "❌ Error: @${BOT_USERNAME} (bot_id=${BOT_ID}, PID=${EXISTING_PID}) is already running."
        exit 1
    fi
fi

echo "🚀 Starting @${BOT_USERNAME} (bot_id=${BOT_ID}) on health port ${PORT}..."
exec "$PYTHON_BIN" "$SCRIPT_DIR/bot.py"
