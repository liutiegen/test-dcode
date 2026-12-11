#!/usr/bin/env bash
# Find the last valid pagination offset of an ACR build log.
#
# Exists because `list-repo-build-record-log` silently returns an empty page past
# the end, so "how long is this log" cannot be answered by asking for a big page
# -- you have to walk the offsets until one comes back empty. The last non-empty
# offset is the one you actually want to read from, to see the failure tail.
#
# Usage:
#   FindLastValidOffset.sh --InstanceId X --RepoId Y --BuildRecordId Z [--Region cn-shanghai] [--Profile p] [--PageSize 100] [--StartOffset 0]
set -euo pipefail

InstanceId=""; RepoId=""; BuildRecordId=""; Region="cn-shanghai"
Profile=""; PageSize=100; StartOffset=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --InstanceId) InstanceId="$2"; shift 2 ;;
    --RepoId) RepoId="$2"; shift 2 ;;
    --BuildRecordId) BuildRecordId="$2"; shift 2 ;;
    --Region) Region="$2"; shift 2 ;;
    --Profile) Profile="$2"; shift 2 ;;
    --PageSize) PageSize="$2"; shift 2 ;;
    --StartOffset) StartOffset="$2"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$InstanceId" || -z "$RepoId" || -z "$BuildRecordId" ]]; then
  cat >&2 <<EOF
Missing mandatory parameters!
Required: --InstanceId --RepoId --BuildRecordId
Optional: --Region --Profile --PageSize --StartOffset
EOF
  exit 1
fi

PROFILE_ARG=()
[[ -n "$Profile" ]] && PROFILE_ARG=(--profile "$Profile")

currentOffset="$StartOffset"
lastValidOffset=""
totalLines=0

while true; do
  echo ">>> Query offset = $currentOffset" >&2
  cliResult=$(aliyun cr list-repo-build-record-log \
      --instance-id "$InstanceId" --repo-id "$RepoId" \
      --build-record-id "$BuildRecordId" \
      --offset "$currentOffset" --region "$Region" "${PROFILE_ARG[@]}" 2>/dev/null || echo '{}')

  # The API reports the page size in TotalCount; 0 means past the end.
  pageCount=$(echo "$cliResult" | jq -r '.TotalCount // 0' 2>/dev/null || echo 0)
  [[ "$pageCount" =~ ^[0-9]+$ ]] || pageCount=0
  echo "    Records on this page: $pageCount" >&2

  if [[ "$pageCount" -le 0 ]]; then
    echo "[STOP] Empty page received." >&2
    break
  fi

  lastValidOffset="$currentOffset"
  totalLines=$(( totalLines + pageCount ))
  currentOffset=$(( currentOffset + PageSize ))
done

echo "=== Result ==="
if [[ -n "$lastValidOffset" ]]; then
  echo "Last valid offset (n): $lastValidOffset"
  echo "Total log lines: $totalLines"
else
  echo "No log records found."
  echo "Total log lines: 0"
fi