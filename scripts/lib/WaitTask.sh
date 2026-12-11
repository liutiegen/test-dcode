#!/usr/bin/env bash
# Poll an `aliyun cs describe-task-info` style task until a terminal state.
#
# The condition is an extended regex matched against the command's output, so the
# same script serves cluster creation, node pool creation, node removal and node
# pool deletion without modification.
#
# Usage:
#   WaitTask.sh --repeat-command 'aliyun cs describe-task-info --task-id X --region Y' \
#               --condition '"state": "fail"|"state": "success"' \
#               [--poll-interval 30] [--max-time 3000]
set -uo pipefail

REPEAT_COMMAND=""; CONDITION=""; POLL_INTERVAL=5; MAX_TIME=300; START_TS=$(date +%s)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repeat-command) REPEAT_COMMAND="$2"; shift 2 ;;
    --condition) CONDITION="$2"; shift 2 ;;
    --poll-interval) POLL_INTERVAL="$2"; shift 2 ;;
    --max-time) MAX_TIME="$2"; shift 2 ;;
    *) echo "ERROR: unknown argument: $1" >&2
       echo "Usage: $0 --repeat-command <cmd> --condition <extended-regex> [--poll-interval <sec>] [--max-time <sec>]" >&2
       exit 1 ;;
  esac
done

if [[ -z "${REPEAT_COMMAND}" || -z "${CONDITION}" ]]; then
  echo "ERROR: --repeat-command and --condition are required" >&2
  exit 1
fi

while true; do
  NOW_TS=$(date +%s)
  ELAPSED=$(( NOW_TS - START_TS ))
  if [[ ${ELAPSED} -ge ${MAX_TIME} ]]; then
    echo "ERROR: timeout after ${MAX_TIME}s, condition [${CONDITION}] not matched" >&2
    exit 2
  fi
  CMD_OUT=$(eval "${REPEAT_COMMAND}")
  if echo "${CMD_OUT}" | grep -qE -- "${CONDITION}"; then
    echo "${CMD_OUT}"
    exit 0
  fi
  sleep "${POLL_INTERVAL}"
done