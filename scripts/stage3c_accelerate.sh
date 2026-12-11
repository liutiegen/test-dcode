#!/usr/bin/env bash
# strategy.accelerate_image_pull:
#   remove build node from the pool but KEEP the ECS -> crictl pull the built
#   image into its data disk (private registry address, same region) ->
#   snapshot the data disk -> delete the ECS -> delete the build pool.
# The run pool is then created FROM that snapshot (instant container start).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
RG="${RG:-rg-aek7k4kwkrgx43i}"
ACR_USER="${ACR_USER:-aliyun0806965638}"
ACR_PASS="${ACR_PASS:-test-nkj1}"
REG_VPC="test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com"
TARGET_REPO="test-llm-compressor/repo-dcode"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage3c] FAILED: $*"; exit 1; }
CLUSTER_ID=$(load CLUSTER_ID); POOL_BUILD=$(load POOL_BUILD); TAG=$(load IMAGE_TAG)
[[ -n "$CLUSTER_ID" && -n "$POOL_BUILD" && -n "$TAG" ]] || die "stage3a + stage2(kaniko) must run first"

say "1. find build node ECS id (resume-aware)"
ECS_ID=$(load BUILD_ECS)
if [[ -z "$ECS_ID" ]]; then
  NODES=$(aliyun cs describe-cluster-nodes --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" --state all --region "$REGION" 2>&1)
  ECS_ID=$(echo "$NODES" | jq -r '.nodes[0].instance_id // empty')
fi
[[ -n "$ECS_ID" ]] || die "no node in build pool"
save BUILD_ECS "$ECS_ID"; echo "  ecs $ECS_ID"

say "2. remove node from pool, keep ECS (skip if already removed)"
IN_POOL=$(aliyun cs describe-cluster-nodes --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" --state all --region "$REGION" 2>/dev/null \
          | jq -r --arg e "$ECS_ID" '[.nodes[]?|select(.instance_id==$e)]|length')
if [[ "$IN_POOL" != "0" ]]; then
  OUT=$(aliyun cs remove-node-pool-nodes --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" \
    --release-node false --drain-node false --instance-ids "[\"$ECS_ID\"]" --concurrency true --region "$REGION" 2>&1)
  TASK=$(echo "$OUT" | jq -r '.task_id // empty')
  echo "  task ${TASK:-none}"
  if [[ -n "$TASK" ]]; then
    bash "$ROOT/scripts/lib/WaitTask.sh" \
      --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
      --condition '"state": *"fail"|"state": *"success"' --poll-interval 15 --max-time 1200 \
      > "$ART/remove_node_task.json" 2>&1 || die "remove-node task failed"
    grep -q '"state": *"success"' "$ART/remove_node_task.json" || die "remove-node not success"
  fi
else
  echo "  already removed"
fi

say "3. crictl pull image into the data disk (containerd root is on it)"
PULLED_TAG=$(jq -r '.Invocation.InvocationResults.InvocationResult[0].Output // ""' "$ART/crictl_pull_result.json" 2>/dev/null | grep -o 'repo-dcode   [a-z0-9-]*' | awk '{print $2}' | head -1)
if grep -q PULL_AND_QUIESCE_OK "$ART/crictl_pull_result.json" 2>/dev/null && [[ "$PULLED_TAG" == "$TAG" ]]; then
  echo "  already pulled + quiesced for $TAG (resume)"
else
CMD='set -e
df -h /var/lib/containerd | tail -1
crictl pull --creds "'"$ACR_USER:$ACR_PASS"'" '"$REG_VPC/$TARGET_REPO:$TAG"'
crictl images | grep repo-dcode
# quiesce so the snapshot is consistent (the RunCommand agent is independent
# of kubelet/containerd). The run-pool nodes restart these on boot.
systemctl stop kubelet 2>/dev/null || true
sleep 3
systemctl stop containerd 2>/dev/null || true
sync
echo PULL_AND_QUIESCE_OK'
INV=$(aliyun ecs run-command --biz-region-id "$REGION" --type RunShellScript --instance-id "$ECS_ID" \
  --region "$REGION" --command-content "$CMD" --timeout 1800 2>&1)
INVOKE_ID=$(echo "$INV" | jq -r '.InvokeId // empty')
[[ -n "$INVOKE_ID" ]] || die "run-command failed: $(echo "$INV" | head -c 300)"
echo "  invoke $INVOKE_ID"
for i in $(seq 1 120); do
  RES=$(aliyun ecs describe-invocation-results --content-encoding PlainText --biz-region-id "$REGION" \
        --invoke-id "$INVOKE_ID" --region "$REGION" 2>/dev/null)
  ST=$(echo "$RES" | jq -r '.Invocation.InvocationResults.InvocationResult[0].InvocationStatus // empty')
  case "$ST" in Success|Failed|Error|Timeout) break ;; esac
  sleep 15
done
echo "$RES" > "$ART/crictl_pull_result.json"
echo "$RES" | jq -r '.Invocation.InvocationResults.InvocationResult[0].Output // ""' | tail -6
[[ "$ST" == "Success" ]] || die "crictl pull status=$ST"
fi

say "4. data disk -> snapshot"
DISK_ID=$(aliyun ecs describe-disks --biz-region-id "$REGION" --instance-id "$ECS_ID" --region "$REGION" 2>/dev/null \
          | jq -r '.Disks.Disk[]?|select(.Type=="data")|.DiskId' | head -1)
[[ -n "$DISK_ID" ]] || die "no data disk on $ECS_ID"
SNAP=$(load SNAPSHOT_ID)
SNAP_NAME=$(aliyun ecs describe-snapshots --biz-region-id "$REGION" --snapshot-ids "[\"$SNAP\"]" --region "$REGION" 2>/dev/null | jq -r '.Snapshots.Snapshot[0].SnapshotName // empty')
if [[ -z "$SNAP" || "$SNAP_NAME" != "dcode-image-$TAG" ]]; then
  # old snapshot (different tag) is obsolete — drop it, snapshot this disk
  if [[ -n "$SNAP" && "$SNAP_NAME" == dcode-image-* ]]; then
    aliyun ecs delete-snapshot --snapshot-id "$SNAP" --biz-force true --region "$REGION" >/dev/null 2>&1 || true
  fi
  SNAP=$(aliyun ecs create-snapshot --disk-id "$DISK_ID" --snapshot-name "dcode-image-$TAG" \
         --description "dcode target image $TAG" --instant-access true --region "$REGION" 2>&1 | jq -r '.SnapshotId // empty')
  [[ -n "$SNAP" ]] || die "create-snapshot failed"
  save SNAPSHOT_ID "$SNAP"
fi
echo "  snapshot $SNAP"
bash "$ROOT/scripts/lib/WaitTask.sh" \
  --repeat-command "aliyun ecs describe-snapshots --biz-region-id $REGION --snapshot-ids '[\"$SNAP\"]' --region $REGION" \
  --condition '"Status": *"accomplished"|"Status": *"failed"' --poll-interval 60 --max-time 7200 \
  > "$ART/snapshot_wait.json" 2>&1 || die "snapshot wait failed"
grep -q '"Status": *"accomplished"' "$ART/snapshot_wait.json" || die "snapshot not accomplished"

say "5. delete ECS + build pool (stop billing)"
aliyun ecs delete-instance --instance-id "$ECS_ID" --biz-force true --force-stop true --region "$REGION" >/dev/null 2>&1 \
  || die "delete ecs failed"
OUT=$(aliyun cs delete-cluster-nodepool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" --biz-force true --region "$REGION" 2>&1)
TASK=$(echo "$OUT" | jq -r '.task_id // empty')
if [[ -n "$TASK" ]]; then
  bash "$ROOT/scripts/lib/WaitTask.sh" \
    --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
    --condition '"state": *"fail"|"state": *"success"' --poll-interval 15 --max-time 1200 >/dev/null 2>&1 || true
fi
save BUILD_ECS ""
{
  echo "# Checklist - stage3c (image acceleration)"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| image | $REG_VPC/$TARGET_REPO:$TAG |"
  echo "| snapshot | $SNAP (accomplished) |"
  echo "| build ecs | $ECS_ID released |"
  echo "| build pool | $POOL_BUILD deleted |"
  echo; echo "**STAGE3C PASSED**"
} > "$CK/stage3c.md"
say "STAGE3C PASSED"