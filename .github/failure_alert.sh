#!/usr/bin/env bash
# Telegram note that a report run failed: failure_alert.sh "<report>".
# The previous edition is still live when this is sent.
set -euo pipefail
if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then echo "no Telegram credentials"; exit 0; fi
curl -fsS --max-time 30 -o /dev/null -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
  --data-urlencode "text=⚠️ $1 FAILED at $(TZ=America/New_York date '+%-I:%M %p ET'). The site may still show the previous edition. Log: ${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
echo "failure alert sent"
