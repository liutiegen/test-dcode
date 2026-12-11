#!/usr/bin/env bash
# Poll an ACR build record until it reaches a terminal state.
#
# The condition literals are copied from a real response: ACR emits compact JSON
# (`"BuildStatus":"SUCCESS"`), so a condition written with a space after the
# colon never matches and the watcher spins to its timeout, which looks exactly
# like a stuck build.
#
# Usage: wait_build.sh --instance-id <i> --repo-id <r> --build-record-id <b> \
#                      [--region cn-shanghai] [--poll-interval 30] [--max-time 5400]
set -uo pipefail

INSTANCE=""; REPO=""; RECORD=""; REGION="${REGION:-cn-shanghai}"
POLL=30; MAX=5400; START=$(date +%s)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --instance-id) INSTANCE="$2"; shift 2 ;;
    --repo-id) REPO="$2"; shift 2 ;;
    --build-record-id) RECORD="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --poll-interval) POLL="$2"; shift 2 ;;
    --max-time) MAX="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done
[[ -n "$INSTANCE" && -n "$REPO" && -n "$RECORD" ]] || {
  echo "usage: $0 --instance-id <i> --repo-id <r> --build-record-id <b>" >&2; exit 1; }

while true; do
  NOW=$(date +%s)
  (( NOW - START >= MAX )) && { echo "TIMEOUT after ${MAX}s" >&2; exit 2; }
  OUT=$(aliyun cr get-repo-build-record-status --instance-id "$INSTANCE" \
          --repo-id "$REPO" --build-record-id "$RECORD" --region "$REGION" 2>&1)
  # an intermittent EOF must not end the wait: retry is the only correct response
  if echo "$OUT" | grep -q '"BuildStatus"'; then
    ST=$(echo "$OUT" | sed -n 's/.*"BuildStatus":"\([A-Z]*\)".*/\1/p')
    echo "[$(date -u +%H:%M:%S)] BuildStatus=$ST"
    case "$ST" in
      SUCCESS) echo "$OUT"; exit 0 ;;
      FAILED|CANCELED|STOPPED) echo "$OUT"; exit 1 ;;
    esac
  else
    echo "[$(date -u +%H:%M:%S)] non-JSON/empty response, retrying: $(echo "$OUT" | head -c 120)"
  fi
  sleep "$POLL"
done