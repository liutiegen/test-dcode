#!/usr/bin/env bash
# Run pool: CPU nodes whose data disk is built FROM the image snapshot, so
# containerd starts with the target image already present (no pull at boot).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
RG="${RG:-rg-aek7k4kwkrgx43i}"
KEYPAIR="${KEYPAIR:-ecs_secret}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage3d] FAILED: $*"; exit 1; }
CLUSTER_ID=$(load CLUSTER_ID); VSW_NODE=$(load VSW_NODE); SNAP=$(load SNAPSHOT_ID)
CPU_JSON=$(load CPU_TYPES_STOCKED | jq -Rc 'split(",")')
[[ -n "$CLUSTER_ID" && -n "$SNAP" ]] || die "stage3a + stage3c must run first"

say "1. run pool from snapshot $SNAP (0 nodes)"
POOL=$(aliyun cs describe-cluster-node-pools --cluster-id "$CLUSTER_ID" --region "$REGION" 2>/dev/null \
       | jq -r '.nodepools[]?|select(.nodepool_info.name=="dcode-run-np")|.nodepool_info.nodepool_id' | head -1)
if [[ -n "$POOL" ]]; then
  # existing pool must use THIS snapshot; otherwise recreate it
  OLD_SNAP=$(aliyun cs describe-cluster-node-pool-detail --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" \
             --region "$REGION" 2>/dev/null | jq -r '.scaling_group.data_disks[0].snapshot_id // empty')
  if [[ "$OLD_SNAP" != "$SNAP" ]]; then
    echo "  pool $POOL uses old snapshot $OLD_SNAP — recreating"
    CUR=$(aliyun cs describe-cluster-node-pool-detail --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" \
          --region "$REGION" 2>/dev/null | jq -r '.status.total_nodes // 0')
    if [[ "$CUR" -gt 0 ]]; then
      aliyun cs scale-cluster-node-pool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" \
        --count "-$CUR" --region "$REGION" >/dev/null 2>&1 || true
      sleep 30
    fi
    OUT=$(aliyun cs delete-cluster-nodepool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" --biz-force true --region "$REGION" 2>&1)
    TASK=$(echo "$OUT" | jq -r '.task_id // empty')
    if [[ -n "$TASK" ]]; then
      bash "$ROOT/scripts/lib/WaitTask.sh" \
        --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
        --condition '"state": *"fail"|"state": *"success"' --poll-interval 15 --max-time 1200 >/dev/null 2>&1 || true
    fi
    POOL=""
  fi
fi
if [[ -z "$POOL" ]]; then
  OUT=$(aliyun cs create-cluster-node-pool \
    --cluster-id "$CLUSTER_ID" \
    --nodepool-info "{\"name\":\"dcode-run-np\",\"type\":\"ess\",\"resource_group_id\":\"$RG\"}" \
    --auto-scaling '{"enable":false}' \
    --management '{"enable":false}' \
    --scaling-group "{\"key_pair\":\"$KEYPAIR\",\"vswitch_ids\":[\"$VSW_NODE\"],\"instance_types\":$CPU_JSON,\"instance_charge_type\":\"PostPaid\",\"image_id\":\"aliyun_4_x64_20G_container_optimized_alibase_20261103.vhd\",\"image_type\":\"AliyunLinux4ContainerOptimized\",\"system_disk_category\":\"cloud_essd\",\"system_disk_performance_level\":\"PL0\",\"data_disks\":[{\"category\":\"cloud_essd\",\"encrypted\":\"false\",\"performance_level\":\"PL0\",\"size\":120,\"snapshot_id\":\"$SNAP\"}],\"system_disk_size\":80,\"desired_size\":0,\"internet_charge_type\":\"PayByTraffic\",\"internet_max_bandwidth_out\":100}" \
    --node-config '{"node_os_config":{}}' \
    --kubernetes-config '{"runtime":"containerd","runtime_version":"2.3.4","unschedulable":false}' \
    --tee-config '{"tee_enable":false}' \
    --region "$REGION" 2>&1)
  echo "$OUT" > "$ART/nodepool_run.json"
  POOL=$(echo "$OUT" | jq -r '.nodepool_id // empty')
  TASK=$(echo "$OUT" | jq -r '.task_id // empty')
  [[ -n "$POOL" ]] || die "run pool create failed: $(echo "$OUT" | head -c 300)"
  if [[ -n "$TASK" ]]; then
    bash "$ROOT/scripts/lib/WaitTask.sh" \
      --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
      --condition '"state": *"fail"|"state": *"success"' --poll-interval 20 --max-time 1800 \
      > "$ART/runpool_task.json" 2>&1 || die "run pool task failed"
    grep -q '"state": *"success"' "$ART/runpool_task.json" || die "run pool task not success"
  fi
fi
save POOL_RUN "$POOL"; echo "  pool $POOL"

say "2. label pool for scheduling"
aliyun cs modify-cluster-node-pool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" \
  --kubernetes-config '{"labels":[{"key":"dcode-role","value":"run"}]}' --region "$REGION" >/dev/null 2>&1
sleep 5
LABELS=$(aliyun cs describe-cluster-node-pool-detail --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" \
         --region "$REGION" 2>/dev/null | jq -r '[.kubernetes_config.labels[]?.key]|join(",")')
[[ "$LABELS" == *dcode-role* ]] || die "label patch did not stick"

say "3. scale to 1"
OUT=$(aliyun cs scale-cluster-node-pool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL" --count 1 --region "$REGION" 2>&1)
TASK=$(echo "$OUT" | jq -r '.task_id // empty')
[[ -n "$TASK" ]] || die "scale failed: $(echo "$OUT" | head -c 300)"
bash "$ROOT/scripts/lib/WaitTask.sh" \
  --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
  --condition '"state": *"fail"|"state": *"success"' --poll-interval 20 --max-time 1800 \
  > "$ART/scale_run_task.json" 2>&1 || die "scale task failed"
grep -q '"state": *"success"' "$ART/scale_run_task.json" || die "scale not success"
KC=$(load KUBECONFIG_PATH)
for i in $(seq 1 40); do
  NODE=$(kubectl --kubeconfig "$KC" get nodes -l dcode-role=run -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
  [[ -n "$NODE" ]] && kubectl --kubeconfig "$KC" get node "$NODE" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' | grep -q True && break
  sleep 15
done
[[ -n "$NODE" ]] || die "run node not ready"
save RUN_NODE "$NODE"
{
  echo "# Checklist - stage3d (run pool)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| pool | $POOL (from snapshot $SNAP) |"
  echo "| node | $NODE (CPU only) |"
  echo; echo "**STAGE3D PASSED**"
} > "$CK/stage3d.md"
say "STAGE3D PASSED node=$NODE"