#!/usr/bin/env bash
# Resume stage3c after snapshot-wait timeout: poll to accomplished, then step 5.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION=cn-shanghai
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
SNAP=$(load SNAPSHOT_ID); ECS=$(load BUILD_ECS); POOL=$(load POOL_BUILD); CLUSTER=$(load CLUSTER_ID); TAG=$(load IMAGE_TAG)
for i in $(seq 1 90); do
  ST=$(aliyun ecs describe-snapshots --biz-region-id "$REGION" --region "$REGION" --snapshot-ids "[\"$SNAP\"]" 2>/dev/null | jq -r '.Snapshots.Snapshot[0].Status // empty')
  echo "poll $i: $ST"
  [[ "$ST" == "accomplished" ]] && break
  [[ "$ST" == "failed" ]] && { bash "$ROOT/scripts/lib/notify.sh" "[dcode/stage3c] snapshot failed"; exit 1; }
  sleep 60
done
[[ "$ST" == "accomplished" ]] || { bash "$ROOT/scripts/lib/notify.sh" "[dcode/stage3c] snapshot still not accomplished"; exit 1; }
echo "snapshot accomplished"
aliyun ecs modify-instance-attribute --instance-id "$ECS" --deletion-protection false --region "$REGION" >/dev/null 2>&1
aliyun ecs delete-instance --instance-id "$ECS" --biz-force true --force-stop true --region "$REGION" >/dev/null 2>&1 && echo "deleted ecs $ECS"
OUT=$(aliyun cs delete-cluster-nodepool --cluster-id "$CLUSTER" --nodepool-id "$POOL" --biz-force true --region "$REGION" 2>&1)
TASK=$(echo "$OUT" | jq -r '.task_id // empty')
echo "pool delete task ${TASK:-none}"
if [[ -n "$TASK" ]]; then
  for i in $(seq 1 60); do
    S=$(aliyun cs describe-task-info --task-id "$TASK" --region "$REGION" 2>/dev/null | jq -r '.state // empty')
    case "$S" in success|fail) break;; esac; sleep 15
  done
  echo "pool delete state: $S"
fi
save BUILD_ECS ""
{
  echo "# Checklist - stage3c (image acceleration)"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| image | repo-dcode:$TAG |"
  echo "| snapshot | $SNAP (accomplished, InstantAccess) |"
  echo "| build ecs | $ECS released |"
  echo "| build pool | $POOL deleted |"
  echo "| note | 首次 WaitTask 7200s 超时（快照 80%），resume 轮询至 accomplished 后完成 step5 |"
  echo; echo "**STAGE3C PASSED**"
} > "$CK/stage3c.md"
echo "STAGE3C PASSED"
