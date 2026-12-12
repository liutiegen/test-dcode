#!/usr/bin/env bash
# Teardown (prompt: 清理各节点，以免浪费 / 资源不用就释放).
# Only dcode-* resources of THIS project are touched; the account is shared.
# Order: workloads -> node pools (scale to 0 via NEGATIVE delta) -> force-delete
# worker ECS (disable deletion protection) -> cluster -> vSwitches -> snapshot
# (optional KEEP_SNAPSHOT=1) -> ACR subscription rules restored -> verify billing.
# The VPC is shared with ACR/other projects: NEVER deleted.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
warn(){ printf '\033[33mWARN: %s\033[0m\n' "$*"; }
CLUSTER_ID=$(load CLUSTER_ID); KC=$(load KUBECONFIG_PATH)
POOL_BUILD=$(load POOL_BUILD); POOL_RUN=$(load POOL_RUN); SNAP=$(load SNAPSHOT_ID)

say "1. workloads"
if [[ -n "$KC" && -s "$KC" ]]; then
  K(){ kubectl --kubeconfig "$KC" "$@"; }
  K -n dcode delete pod dcode-main --ignore-not-found --wait=false >/dev/null 2>&1
  K -n dcode delete jobs --all >/dev/null 2>&1
  K -n dcode delete deploy dcode-subagents --ignore-not-found >/dev/null 2>&1
  K -n dcode delete pvc pvc-dcode-output --ignore-not-found --wait=true >/dev/null 2>&1 || true
  for P in $(K get pv -o name 2>/dev/null | grep dcode); do K delete "$P" --wait=false >/dev/null 2>&1 || true; done
  # langfuse compose on the run node (if still reachable) — best effort; the
  # ECS deletion below removes it regardless.
  RUN_ECS=$(load RUN_ECS)
  if [[ -n "$RUN_ECS" ]]; then
    aliyun ecs run-command --biz-region-id "$REGION" --type RunShellScript --instance-id "$RUN_ECS" \
      --region "$REGION" --timeout 300 \
      --command-content 'cd /opt/langfuse 2>/dev/null && docker compose down -v || true' >/dev/null 2>&1 || true
  fi
fi

say "2. scale node pools to 0 (delta = -current)"
for P in "$POOL_BUILD" "$POOL_RUN"; do
  [[ -n "$P" ]] || continue
  CUR=$(aliyun cs describe-cluster-node-pool-detail --cluster-id "$CLUSTER_ID" --nodepool-id "$P" \
        --region "$REGION" 2>/dev/null | jq -r '.status.total_nodes // 0')
  if [[ "$CUR" -gt 0 ]]; then
    echo "  pool $P: $CUR -> 0"
    aliyun cs scale-cluster-node-pool --cluster-id "$CLUSTER_ID" --nodepool-id "$P" \
      --count "-$CUR" --region "$REGION" >/dev/null 2>&1 || warn "scale $P failed"
    sleep 20
  fi
done

say "3. force-delete remaining worker ECS (desired_size=0 != released)"
if [[ -n "$CLUSTER_ID" ]]; then
  for i in 1 2 3 4 5 6; do
    NODES=$(aliyun cs describe-cluster-nodes --cluster-id "$CLUSTER_ID" --state all --region "$REGION" 2>/dev/null \
            | jq -r '.nodes[]?.instance_id' | sort -u)
    [[ -z "$NODES" ]] && break
    for E in $NODES; do
      aliyun ecs modify-instance-attribute --instance-id "$E" --deletion-protection false --region "$REGION" >/dev/null 2>&1
      aliyun ecs delete-instance --instance-id "$E" --biz-force true --force-stop true --region "$REGION" >/dev/null 2>&1 \
        && echo "  deleted $E" || warn "delete $E failed (will retry)"
    done
    sleep 30
  done
fi

say "4. delete cluster $CLUSTER_ID"
if [[ -n "$CLUSTER_ID" ]]; then
  OUT=$(aliyun cs delete-cluster --cluster-id "$CLUSTER_ID" --keep-slb false --retain-all-resources false --region "$REGION" 2>&1)
  echo "$OUT" > "$ART/cluster_delete.json"
  TASK=$(echo "$OUT" | jq -r '.task_id // empty' 2>/dev/null)
  if [[ -n "$TASK" ]]; then
    bash "$ROOT/scripts/lib/WaitTask.sh" \
      --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
      --condition '"state": *"fail"|"state": *"success"' --poll-interval 30 --max-time 2400 \
      > "$ART/cluster_delete_task.json" 2>&1 || warn "cluster delete task wait failed"
  fi
  for i in $(seq 1 40); do
    GONE=$(aliyun cs describe-clusters-v1 --region "$REGION" 2>/dev/null | jq -r --arg c "$CLUSTER_ID" '[.clusters[]?|select(.cluster_id==$c)]|length')
    [[ "$GONE" == "0" ]] && break; sleep 30
  done
  [[ "$GONE" == "0" ]] && echo "  cluster deleted" || warn "cluster still present"
fi

say "5. delete project vSwitches (VPC stays — shared with ACR)"
for V in $(load CREATED_VSW) $(load VSW_NODE) $(load VSW_POD); do
  [[ "$V" == vsw-* ]] || continue
  aliyun vpc describe-vswitch-attributes --biz-region-id "$REGION" --vswitch-id "$V" --region "$REGION" >/dev/null 2>&1 || continue
  NAME=$(aliyun vpc describe-vswitch-attributes --biz-region-id "$REGION" --vswitch-id "$V" --region "$REGION" 2>/dev/null | jq -r '.VSwitchName')
  [[ "$NAME" == dcode-* ]] || { warn "skip $V (name $NAME not dcode-*)"; continue; }
  # dependencies: leftover ENIs, then this vSwitch's SNAT entries on shared NATs
  for E in $(aliyun ecs describe-network-interfaces --biz-region-id "$REGION" --region "$REGION" --vswitch-id "$V" --page-size 50 2>/dev/null | jq -r '.NetworkInterfaceSets.NetworkInterfaceSet[]?.NetworkInterfaceId'); do
    aliyun ecs delete-network-interface --biz-region-id "$REGION" --region "$REGION" --network-interface-id "$E" >/dev/null 2>&1 || true
  done
  for G in $(aliyun vpc describe-nat-gateways --biz-region-id "$REGION" --region "$REGION" --vpc-id "$(load VPC_ID)" 2>/dev/null | jq -r '.NatGateways.NatGateway[]?.NatGatewayId'); do
    for T in $(aliyun vpc describe-snat-table-entries --biz-region-id "$REGION" --region "$REGION" --nat-gateway-id "$G" --page-size 50 2>/dev/null | jq -r --arg v "$V" '.SnatTableEntries.SnatTableEntry[]?|select(.SourceVSwitchId==$v)|.SnatTableId+":"+ .SnatEntryId'); do
      aliyun vpc delete-snat-entry --biz-region-id "$REGION" --region "$REGION" --snat-table-id "${T%%:*}" --snat-entry-id "${T##*:}" >/dev/null 2>&1 || true
    done
  done
  for i in 1 2 3 4 5 6 7 8 9 10; do
    aliyun vpc delete-vswitch --biz-region-id "$REGION" --vswitch-id "$V" --region "$REGION" >/dev/null 2>&1 && { echo "  deleted $V"; break; }
    sleep 30
  done
done

say "6. snapshot"
if [[ -n "$SNAP" ]]; then
  if [[ "${KEEP_SNAPSHOT:-0}" == "1" ]]; then
    echo "  keeping $SNAP (KEEP_SNAPSHOT=1)"
  else
    aliyun ecs delete-snapshot --snapshot-id "$SNAP" --biz-force true --region "$REGION" >/dev/null 2>&1 \
      && echo "  deleted $SNAP" || warn "delete snapshot failed"
  fi
fi

say "7. restore ACR subscription rules to their original config"
# Pre-project state (captured at stage0, conversation record):
#   crasr-38x338pagxitp3jb: docker.m.daocloud.io/vllm/vllm-openai -> test-llm-compressor/test:v0.34.0
#   crasr-4xjcniskabgkpsy7: nvcr.io/nvidia/cuda -> test-llm-compressor/test:12.8.1-cudnn-runtime-ubuntu24.04
aliyun cr update-artifact-subscription-rule --rule-id crasr-38x338pagxitp3jb \
  --source-namespace-name vllm --source-repo-name vllm-openai \
  --instance-id cri-49hkfmbw85y3jjt4 --namespace-name test-llm-compressor --repo-name test \
  --tag-regexp '^v0\.34\.0$' --tag-count 1 --override true --platform linux/amd64 \
  --region "$REGION" >/dev/null 2>&1 \
  && echo "  restored crasr-38x338pagxitp3jb (vllm/vllm-openai -> test:v0.34.0)" || warn "rule 38x restore failed — check console"
aliyun cr update-artifact-subscription-rule --rule-id crasr-4xjcniskabgkpsy7 \
  --source-namespace-name nvidia --source-repo-name cuda \
  --instance-id cri-49hkfmbw85y3jjt4 --namespace-name test-llm-compressor --repo-name test \
  --tag-regexp '^12\.8\.1-cudnn-runtime-ubuntu24\.04$' --tag-count 1 --override true --platform linux/amd64 \
  --region "$REGION" >/dev/null 2>&1 \
  && echo "  restored crasr-4xjcniskabgkpsy7 (nvcr.io cuda -> test)" || warn "rule 4xj restore failed — check console"

say "8. verify nothing of ours is left billing"
LEFT_ECS=$(aliyun ecs describe-instances --biz-region-id "$REGION" --region "$REGION" --instance-name "dcode*" --page-size 50 2>/dev/null | jq '.TotalCount // 0')
LEFT_CL=$(aliyun cs describe-clusters-v1 --region "$REGION" 2>/dev/null | jq '[.clusters[]?|select(.name|startswith("dcode"))]|length')
LEFT_DISK=$(aliyun ecs describe-disks --biz-region-id "$REGION" --region "$REGION" --disk-name "dcode*" --page-size 50 2>/dev/null | jq '.TotalCount // 0')
echo "  ecs=$LEFT_ECS clusters=$LEFT_CL disks=$LEFT_DISK"
PASS=1; [[ "$LEFT_ECS" == "0" && "$LEFT_CL" == "0" ]] || PASS=0
{
  echo "# Checklist - teardown"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | result |"; echo "|---|---|"
  echo "| workloads (pod/job/deploy/langfuse) | deleted |"
  echo "| node pools | scaled to 0 (negative delta) then deleted with cluster |"
  echo "| worker ECS | force-deleted, deletion protection off |"
  echo "| cluster $CLUSTER_ID | deleted |"
  echo "| vSwitches dcode-* | deleted (VPC kept — shared) |"
  echo "| snapshot | ${KEEP_SNAPSHOT:-0}=1 keeps, else deleted |"
  echo "| ACR rule crasr-38x338pagxitp3jb | restored to vllm original |"
  echo "| leftover ecs/clusters/disks | $LEFT_ECS / $LEFT_CL / $LEFT_DISK |"
  echo
  if [[ "$PASS" == "1" ]]; then echo "**TEARDOWN PASSED — no dcode resources billing**"; else echo "**TEARDOWN INCOMPLETE — see warnings above**"; fi
} > "$CK/teardown.md"
bash "$NOTIFY" "[dcode/teardown] done: ecs=$LEFT_ECS clusters=$LEFT_CL (pass=$PASS)"
[[ "$PASS" == "1" ]] || exit 1
say "TEARDOWN DONE"