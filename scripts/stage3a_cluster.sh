#!/usr/bin/env bash
# Stage 3a: cluster + node pools (all CPU, desired_size=0) in the ACR-linked VPC.
#
# The workload (multi-agent orchestration + benchmark against a remote model
# API) needs NO GPU: every pool here is CPU-only by design (deviations D3).
# Region == registry region (cn-shanghai), so no snapshot copy is needed.
#
# Pools:
#   dcode-build-np : empty 120G data disk; builds the image with kaniko and
#                    pulls it via crictl into the data disk (stage2b/3c).
#   dcode-run-np   : data disk from that snapshot; runs subagents + langfuse +
#                    the dcode main agent (stage3d).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
ZONE="${ZONE:-cn-shanghai-n}"
RG="${RG:-rg-aek7k4kwkrgx43i}"
VPC_ID="${VPC_ID:-vpc-uf60rmh8tz5wdtl4kwrdx}"
KEYPAIR="${KEYPAIR:-ecs_secret}"
CLUSTER_NAME="${CLUSTER_NAME:-dcode-cluster}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"
STATE="$ART/state.env"; touch "$STATE"

say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
log(){ echo "  $*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage3a] FAILED: $*"; exit 1; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }

CPU_TYPES='["ecs.c7.2xlarge","ecs.g7.2xlarge","ecs.c7.xlarge","ecs.g7.xlarge","ecs.c6.2xlarge","ecs.g6.2xlarge"]'

say "1. CPU stock at $ZONE"
STOCK=""
for attempt in 1 2 3; do
  if aliyun ecs describe-available-resource --biz-region-id "$REGION" --region "$REGION" \
       --destination-resource InstanceType --instance-charge-type PostPaid --zone-id "$ZONE" \
       > "$ART/available_resource.json" 2>/dev/null; then
    STOCK=$(jq -r --argjson want "$CPU_TYPES" \
      '[.AvailableZones.AvailableZone[]?.AvailableResources.AvailableResource[]?.SupportedResources.SupportedResource[]?
        | select(.Value as $v | $want | index($v)) | select(.Status=="Available") | .Value] | unique | join(",")' \
      "$ART/available_resource.json" 2>/dev/null)
    [[ -n "$STOCK" ]] && break
  fi
  sleep 10
done
[[ -n "$STOCK" ]] || die "no CPU stock at $ZONE"
log "stocked: $STOCK"; save CPU_TYPES_STOCKED "$STOCK"
CPU_JSON=$(echo "$STOCK" | jq -Rc 'split(",")')

say "2. key pair"
PEM="$HOME/ecs_secrets/$REGION/$KEYPAIR.pem"
mkdir -p "$(dirname "$PEM")"
if [[ ! -s "$PEM" ]]; then
  aliyun ecs describe-key-pairs --biz-region-id "$REGION" --region "$REGION" \
      --key-pair-names "[\"$KEYPAIR\"]" 2>/dev/null | jq -e '.KeyPairs.KeyPair[0]' >/dev/null \
    && aliyun ecs delete-key-pairs --biz-region-id "$REGION" --region "$REGION" \
         --key-pair-names "[\"$KEYPAIR\"]" >/dev/null 2>&1
  aliyun ecs create-key-pair --biz-region-id "$REGION" --region "$REGION" \
    --biz-key-pair-name "$KEYPAIR" 2>/dev/null | jq -r '.PrivateKeyBody' > "$PEM"
  chmod 600 "$PEM"
fi
[[ -s "$PEM" ]] || die "empty private key"
log "key pair ready"

say "3. vSwitches in the ACR-linked VPC"
mk_vsw(){
  local name="$1" cidr="$2" id
  id=$(aliyun vpc describe-vswitches --biz-region-id "$REGION" --region "$REGION" --vpc-id "$VPC_ID" 2>/dev/null \
       | jq -r --arg n "$name" '.VSwitches.VSwitch[]?|select(.VSwitchName==$n)|.VSwitchId' | head -1)
  if [[ -z "$id" ]]; then
    id=$(aliyun vpc create-vswitch --biz-region-id "$REGION" --region "$REGION" \
         --zone-id "$ZONE" --cidr-block "$cidr" --vpc-id "$VPC_ID" --vswitch-name "$name" 2>&1 | jq -r '.VSwitchId // empty')
    [[ -n "$id" ]] || { echo "create-vswitch $name failed" >&2; return 1; }
    save CREATED_VSW "${CREATED_VSW:-} $id"
  fi
  echo "$id"
}
VSW_NODE=$(mk_vsw dcode-node-vsw 10.162.0.0/24) || die "node vSwitch"
VSW_POD=$(mk_vsw dcode-pod-vsw 10.163.0.0/24) || die "pod vSwitch"
log "node=$VSW_NODE pod=$VSW_POD"
save VPC_ID "$VPC_ID"; save VSW_NODE "$VSW_NODE"; save VSW_POD "$VSW_POD"

say "4. ACK cluster $CLUSTER_NAME"
CLUSTER_ID=$(load CLUSTER_ID)
[[ -n "$CLUSTER_ID" ]] || CLUSTER_ID=$(aliyun cs describe-clusters-v1 --region "$REGION" 2>/dev/null \
  | jq -r --arg n "$CLUSTER_NAME" '.clusters[]?|select(.name==$n)|.cluster_id' | head -1)
if [[ -n "$CLUSTER_ID" ]]; then
  log "reusing cluster $CLUSTER_ID"
else
  K8S_VERSION=$(aliyun cs describe-kubernetes-version-metadata --biz-region "$REGION" \
    --cluster-type ManagedKubernetes --region "$REGION" 2>/dev/null \
    | jq -r 'if type=="array" then .[0].version else .[keys[0]] end')
  [[ -n "$K8S_VERSION" && "$K8S_VERSION" != "null" ]] || die "cannot query k8s versions"
  log "kubernetes $K8S_VERSION"
  OUT=$(aliyun cs create-cluster \
    --addons name=metrics-server \
    --addons name=coredns \
    --addons name=csi-plugin \
    --addons name=managed-csiprovisioner \
    --addons '{"name":"terway-eniip","config":"{\"IPVlan\":\"false\",\"NetworkPolicy\":\"false\",\"ENITrunking\":\"true\"}"}' \
    --addons name=ack-node-local-dns \
    --addons name=ack-node-problem-detector \
    --cluster-spec ack.pro.small \
    --cluster-type ManagedKubernetes \
    --deletion-protection false \
    --endpoint-public-access true \
    --ip-stack ipv4 \
    --kubernetes-version "$K8S_VERSION" \
    --name "$CLUSTER_NAME" \
    --pod-vswitch-ids "$VSW_POD" \
    --biz-region-id "$REGION" \
    --resource-group-id "$RG" \
    --service-cidr 192.168.0.0/16 \
    --snat-entry true \
    --timezone Asia/Shanghai \
    --vpcid "$VPC_ID" \
    --vswitch-ids "$VSW_NODE" \
    --region "$REGION" 2>&1)
  echo "$OUT" > "$ART/cluster_create.json"
  CLUSTER_ID=$(echo "$OUT" | jq -r '.cluster_id // empty')
  TASK_ID=$(echo "$OUT" | jq -r '.task_id // empty')
  [[ -n "$CLUSTER_ID" ]] || die "create-cluster failed: $(echo "$OUT" | head -c 400)"
  log "cluster $CLUSTER_ID creating (task ${TASK_ID:-none})"
  if [[ -n "$TASK_ID" ]]; then
    bash "$ROOT/scripts/lib/WaitTask.sh" \
      --repeat-command "aliyun cs describe-task-info --task-id $TASK_ID --region $REGION" \
      --condition '"state": *"fail"|"state": *"success"' \
      --poll-interval 30 --max-time 3000 > "$ART/cluster_task.json" 2>&1 || die "cluster task failed"
    grep -q '"state": *"success"' "$ART/cluster_task.json" || die "cluster task not success"
  fi
fi
save CLUSTER_ID "$CLUSTER_ID"

say "5. kubeconfig + kubectl"
KC="$HOME/.kube/config_$CLUSTER_ID"; mkdir -p "$HOME/.kube"
aliyun cs describe-cluster-user-kubeconfig --cluster-id "$CLUSTER_ID" \
  --private-ip-address false --region "$REGION" 2>/dev/null | jq -r '.config' > "$KC"
[[ -s "$KC" ]] || die "empty kubeconfig"
chmod 600 "$KC"; save KUBECONFIG_PATH "$KC"
for i in $(seq 1 20); do kubectl --kubeconfig "$KC" get nodes >/dev/null 2>&1 && break; sleep 15; done
kubectl --kubeconfig "$KC" get nodes || die "kubectl cannot reach cluster"
CANI=$(kubectl --kubeconfig "$KC" auth can-i '*' '*' -A 2>&1 | head -1)
[[ "$CANI" == "yes" ]] || die "not cluster-admin ($CANI)"
log "kubectl OK, cluster-admin"

say "6. node pools at desired_size=0"
mk_pool(){  # mk_pool <name> <data-disk-json>
  local name="$1" disk="$2" out pool task
  pool=$(aliyun cs describe-cluster-node-pools --cluster-id "$CLUSTER_ID" --region "$REGION" 2>/dev/null \
         | jq -r --arg n "$name" '.nodepools[]?|select(.nodepool_info.name==$n)|.nodepool_info.nodepool_id' | head -1)
  if [[ -n "$pool" ]]; then echo "$pool"; return 0; fi
  out=$(aliyun cs create-cluster-node-pool \
    --cluster-id "$CLUSTER_ID" \
    --nodepool-info "{\"name\":\"$name\",\"type\":\"ess\",\"resource_group_id\":\"$RG\"}" \
    --auto-scaling '{"enable":false}' \
    --management '{"enable":false}' \
    --scaling-group "{\"key_pair\":\"$KEYPAIR\",\"vswitch_ids\":[\"$VSW_NODE\"],\"instance_types\":$CPU_JSON,\"instance_charge_type\":\"PostPaid\",\"image_id\":\"aliyun_4_x64_20G_container_optimized_alibase_20261103.vhd\",\"image_type\":\"AliyunLinux4ContainerOptimized\",\"system_disk_category\":\"cloud_essd\",\"system_disk_performance_level\":\"PL0\",\"data_disks\":[$disk],\"system_disk_size\":80,\"desired_size\":0,\"internet_charge_type\":\"PayByTraffic\",\"internet_max_bandwidth_out\":100}" \
    --node-config '{"node_os_config":{}}' \
    --kubernetes-config '{"runtime":"containerd","runtime_version":"2.3.4","unschedulable":false}' \
    --tee-config '{"tee_enable":false}' \
    --region "$REGION" 2>&1)
  echo "$out" > "$ART/nodepool_$name.json"
  pool=$(echo "$out" | jq -r '.nodepool_id // empty')
  task=$(echo "$out" | jq -r '.task_id // empty')
  [[ -n "$pool" ]] || { echo "pool $name: $(echo "$out" | head -c 300)" >&2; return 1; }
  if [[ -n "$task" ]]; then
    bash "$ROOT/scripts/lib/WaitTask.sh" \
      --repeat-command "aliyun cs describe-task-info --task-id $task --region $REGION" \
      --condition '"state": *"fail"|"state": *"success"' \
      --poll-interval 20 --max-time 1800 > "$ART/nodepool_${name}_task.json" 2>&1 || return 1
    grep -q '"state": *"success"' "$ART/nodepool_${name}_task.json" || return 1
  fi
  echo "$pool"
}
POOL_BUILD=$(mk_pool dcode-build-np '{"category":"cloud_essd","encrypted":"false","performance_level":"PL0","size":120}') \
  || die "build pool failed"
save POOL_BUILD "$POOL_BUILD"; log "build pool $POOL_BUILD (0 nodes)"

{
  echo "# Checklist - stage3a"; echo; echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| region/zone | $REGION / $ZONE |"
  echo "| vpc | $VPC_ID (ACR-linked) |"
  echo "| vswitches | $VSW_NODE / $VSW_POD |"
  echo "| cluster | $CLUSTER_ID |"
  echo "| kubeconfig | $KC |"
  echo "| build pool | $POOL_BUILD (0 nodes, CPU only) |"
  echo "| cpu stock | $STOCK |"
  echo; echo "**STAGE3A PASSED** — nothing billing yet (0 nodes)"
} > "$CK/stage3a.md"
say "STAGE3A PASSED"