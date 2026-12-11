#!/usr/bin/env bash
# Stage 3b: namespace + secrets + OSS PV/PVC + subagent Deployment + self-hosted
# Langfuse (docker compose ON the run node, host network) + verify /ok & graphs.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
ACR_USER="${ACR_USER:-aliyun0806965638}"
ACR_PASS="${ACR_PASS:-test-nkj1}"
REG_VPC="test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com"
REG_PUBLIC="test-acr-business-registry.cn-shanghai.cr.aliyuncs.com"
TARGET_REPO="test-llm-compressor/repo-dcode"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage3b] FAILED: $*"; exit 1; }
CLUSTER_ID=$(load CLUSTER_ID); KC=$(load KUBECONFIG_PATH); TAG=$(load IMAGE_TAG)
RUN_NODE=$(load RUN_NODE); POOL_RUN=$(load POOL_RUN)
[[ -n "$CLUSTER_ID" && -n "$KC" && -n "$TAG" && -n "$RUN_NODE" ]] || die "stage3a/2/3c/3d must run first"
K(){ kubectl --kubeconfig "$KC" "$@"; }
PEM="$HOME/ecs_secrets/$REGION/ecs_secret.pem"

# --- run remote commands on the run node via ECS RunCommand -------------------
ECS_ID=$(K get node "$RUN_NODE" -o jsonpath='{.spec.providerID}' | awk -F. '{print $NF}')
[[ -n "$ECS_ID" ]] || die "cannot resolve run node ECS id"
save RUN_ECS "$ECS_ID"
run_on_node(){  # run_on_node <script-file> <timeout-s> ; prints output, rc!=0 on failure
  local script="$1" tmo="${2:-1800}" inv id res st
  inv=$(aliyun ecs run-command --biz-region-id "$REGION" --type RunShellScript \
        --instance-id "$ECS_ID" --region "$REGION" \
        --command-content "$(cat "$script")" --timeout "$tmo" 2>&1)
  id=$(echo "$inv" | jq -r '.InvokeId // empty')
  [[ -n "$id" ]] || { echo "run-command failed: $(echo "$inv" | head -c 300)" >&2; return 1; }
  for i in $(seq 1 $((tmo/15 + 10))); do
    res=$(aliyun ecs describe-invocation-results --content-encoding PlainText \
          --biz-region-id "$REGION" --invoke-id "$id" --region "$REGION" 2>/dev/null)
    st=$(echo "$res" | jq -r '.Invocation.InvocationResults.InvocationResult[0].InvocationStatus // empty')
    case "$st" in Success|Failed|Error|Timeout) break ;; esac
    sleep 15
  done
  echo "$res" | jq -r '.Invocation.InvocationResults.InvocationResult[0].Output // ""'
  [[ "$st" == "Success" ]]
}

say "1. namespace + secrets"
K apply -f "$ROOT/k8s/00_namespace.yaml" >/dev/null || die namespace
AUTH=$(printf '%s:%s' "$ACR_USER" "$ACR_PASS" | base64 -w0)
DOCKERCFG=$(printf '{"auths":{"%s":{"auth":"%s"},"%s":{"auth":"%s"}}}' "$REG_VPC" "$AUTH" "$REG_PUBLIC" "$AUTH")
K -n dcode create secret generic acr-cred --type=kubernetes.io/dockerconfigjson \
  --from-literal=.dockerconfigjson="$DOCKERCFG" --dry-run=client -o yaml | K apply -f - >/dev/null
AKID=$(awk -F= '/accessKeyID/{print $2}' ~/.ossutilconfig)
AKSEC=$(awk -F= '/accessKeySecret/{print $2}' ~/.ossutilconfig)
[[ -n "$AKID" && -n "$AKSEC" ]] || die "no OSS AK in ~/.ossutilconfig"
K -n dcode create secret generic oss-ak --from-literal=akId="$AKID" --from-literal=akSecret="$AKSEC" \
  --dry-run=client -o yaml | K apply -f - >/dev/null

# Langfuse project keys, pre-provisioned via LANGFUSE_INIT_* (no UI needed).
LF_PUB=$(load LANGFUSE_PUBLIC_KEY); LF_SEC=$(load LANGFUSE_SECRET_KEY)
if [[ -z "$LF_PUB" || -z "$LF_SEC" ]]; then
  LF_PUB="pk-lf-dcode-$(openssl rand -hex 8)"; LF_SEC="sk-lf-dcode-$(openssl rand -hex 16)"
  save LANGFUSE_PUBLIC_KEY "$LF_PUB"; save LANGFUSE_SECRET_KEY "$LF_SEC"
fi
OPENAI_KEY=$(grep '^OPENAI_API_KEY=' "$ROOT/.env" | cut -d= -f2-)
TAVILY_KEY=$(grep '^TAVILY_API_KEY=' "$ROOT/.env" | cut -d= -f2-)
[[ -n "$OPENAI_KEY" ]] || die "OPENAI_API_KEY missing from .env"
K -n dcode create secret generic dcode-env \
  --from-literal=OPENAI_API_KEY="$OPENAI_KEY" \
  --from-literal=TAVILY_API_KEY="$TAVILY_KEY" \
  --from-literal=LANGFUSE_PUBLIC_KEY="$LF_PUB" \
  --from-literal=LANGFUSE_SECRET_KEY="$LF_SEC" \
  --from-literal=LANGFUSE_HOST="http://$(K get node "$RUN_NODE" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}'):3000" \
  --from-literal=PEER_COMM_ENABLED=1 \
  --dry-run=client -o yaml | K apply -f - >/dev/null
RUN_IP=$(K get node "$RUN_NODE" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}')
save RUN_IP "$RUN_IP"; echo "  run node $RUN_NODE ip=$RUN_IP ecs=$ECS_ID"

say "2. OSS PV/PVC"
K apply -f "$ROOT/k8s/10_pv_pvc_oss.yaml" >/dev/null || die pv/pvc
PH=""
for i in $(seq 1 30); do
  PH=$(K -n dcode get pvc pvc-dcode-output -o jsonpath='{.status.phase}' 2>/dev/null)
  [[ "$PH" == "Bound" ]] && break; sleep 4
done
[[ "$PH" == "Bound" ]] || die "pvc not Bound ($PH)"

say "3. langfuse on the run node (compose, host network)"
LF_DIR="$ART/langfuse_remote"; mkdir -p "$LF_DIR"
cp "$ROOT/deploy/langfuse-compose.yml" "$LF_DIR/docker-compose.yml"
ENCKEY=$(load LANGFUSE_ENCRYPTION_KEY); [[ -n "$ENCKEY" ]] || { ENCKEY=$(openssl rand -hex 32); save LANGFUSE_ENCRYPTION_KEY "$ENCKEY"; }
cat > "$LF_DIR/.env" <<EOF
LANGFUSE_IMAGE_TAG=4.97.0
ENCRYPTION_KEY=$ENCKEY
NEXTAUTH_URL=http://$RUN_IP:3000
LANGFUSE_PUBLIC_KEY=$LF_PUB
LANGFUSE_SECRET_KEY=$LF_SEC
EOF
cat > "$LF_DIR/install.sh" <<'EOS'
set -euo pipefail
mkdir -p /opt/langfuse && cd /opt/langfuse
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://mirrors.aliyun.com/docker-ce/linux/static/stable/x86_64/docker-27.5.1.tgz -o /tmp/docker.tgz
  tar xzf /tmp/docker.tgz -C /tmp
  install /tmp/docker/dockerd /tmp/docker/docker /tmp/docker/containerd /tmp/docker/containerd-shim-runc-v2 /tmp/docker/runc /tmp/docker/docker-init /tmp/docker/docker-proxy /usr/local/bin/
  cat > /etc/systemd/system/dockerd.service <<'UNIT'
[Unit]
Description=dockerd (static)
After=network.target
[Service]
ExecStart=/usr/local/bin/dockerd --data-root /var/lib/docker --registry-mirror=https://dockerproxy.net
Restart=always
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload && systemctl enable --now dockerd
fi
for i in $(seq 1 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker compose version >/dev/null 2>&1 || {
  mkdir -p /usr/local/lib/docker/cli-plugins
  curl -fsSL "https://files.m.daocloud.io/github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-x86_64" \
    -o /usr/local/lib/docker/cli-plugins/docker-compose \
    || curl -fsSL "https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-x86_64" \
    -o /usr/local/lib/docker/cli-plugins/docker-compose
  chmod +x /usr/local/lib/docker/cli-plugins/docker-compose
}
# pull each image with retries — the proxy intermittently 500s under parallel load
for img in $(docker compose config --images); do
  ok=0
  for try in 1 2 3 4 5; do
    docker pull "$img" && { ok=1; break; }
    echo "retry $try for $img"; sleep 15
  done
  [ "$ok" = 1 ] || { echo "PULL_FAILED $img"; exit 1; }
done
docker compose up -d --no-build
for i in $(seq 1 90); do
  curl -fsS http://127.0.0.1:3000/api/public/health >/dev/null 2>&1 && { echo LANGFUSE_UP; exit 0; }
  sleep 10
done
docker compose ps; docker compose logs --tail=30 langfuse-web
echo LANGFUSE_NOT_UP; exit 1
EOS
# ship files via base64 in the same RunCommand (small)
{
  echo "set -e; mkdir -p /opt/langfuse"
  echo "echo '$(base64 -w0 "$LF_DIR/docker-compose.yml")' | base64 -d > /opt/langfuse/docker-compose.yml"
  echo "echo '$(base64 -w0 "$LF_DIR/.env")' | base64 -d > /opt/langfuse/.env"
  cat "$LF_DIR/install.sh"
} > "$LF_DIR/bootstrap.sh"
run_on_node "$LF_DIR/bootstrap.sh" 2400 > "$ART/langfuse_install.log" 2>&1 || { tail -30 "$ART/langfuse_install.log"; die "langfuse install"; }
grep -q LANGFUSE_UP "$ART/langfuse_install.log" || { tail -30 "$ART/langfuse_install.log"; die "langfuse not healthy"; }
echo "  langfuse healthy at http://$RUN_IP:3000"

say "4. subagent deployment"
# selector-less Service so terway pods reach langfuse on the node (kube-proxy path)
cat <<EOF | K apply -f - >/dev/null
apiVersion: v1
kind: Service
metadata: {name: langfuse-node, namespace: dcode}
spec:
  ports: [{port: 3000, targetPort: 3000, protocol: TCP}]
---
apiVersion: discovery.k8s.io/v1
kind: EndpointSlice
metadata:
  name: langfuse-node-1
  namespace: dcode
  labels: {kubernetes.io/service-name: langfuse-node}
addressType: IPv4
ports: [{port: 3000}]
endpoints: [{addresses: ["$RUN_IP"]}]
EOF
sed -e "s|__IMAGE_TAG__|$TAG|" "$ROOT/k8s/20_subagents.yaml" > "$ART/subagents.yaml"
K apply -f "$ART/subagents.yaml" >/dev/null || die deploy
for i in $(seq 1 60); do
  READY=$(K -n dcode get deploy dcode-subagents -o jsonpath='{.status.readyReplicas}' 2>/dev/null)
  [[ "$READY" == "1" ]] && break; sleep 10
done
[[ "$READY" == "1" ]] || { K -n dcode describe pod -l app=dcode-subagents | tail -25; die "subagents not ready"; }

say "5. verify /ok + graphs from inside the cluster"
K -n dcode delete pod dcode-verify --ignore-not-found >/dev/null 2>&1
K -n dcode run dcode-verify --image="$REG_VPC/$TARGET_REPO:$TAG" --restart=Never \
  --overrides='{"spec":{"nodeSelector":{"dcode-role":"run"},"imagePullSecrets":[{"name":"acr-cred"}],"containers":[{"name":"dcode-verify","image":"'"$REG_VPC/$TARGET_REPO:$TAG"'","command":["bash","-c","curl -fsS http://dcode-subagents:2024/ok && echo && curl -fsS -X POST http://dcode-subagents:2024/assistants/search -H \"Content-Type: application/json\" -d \"{\\\"limit\\\":10}\" | jq -r \".[].graph_id\" | sort -u"]}]}}' >/dev/null
for i in $(seq 1 40); do
  ST=$(K -n dcode get pod dcode-verify -o jsonpath='{.status.phase}' 2>/dev/null)
  case "$ST" in Succeeded|Failed) break ;; esac; sleep 5
done
K -n dcode logs dcode-verify > "$ART/verify_subagents.log" 2>&1
cat "$ART/verify_subagents.log"
[[ "$ST" == "Succeeded" ]] && grep -q coder "$ART/verify_subagents.log" && grep -q researcher "$ART/verify_subagents.log" \
  || die "subagent server verification failed"
K -n dcode delete pod dcode-verify --ignore-not-found >/dev/null 2>&1

{
  echo "# Checklist - stage3b (deploy)"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| run node | $RUN_NODE ($RUN_IP, ecs $ECS_ID, CPU) |"
  echo "| subagents | dcode-subagents:2024 (image $TAG) ready, graphs coder+researcher |"
  echo "| langfuse | http://$RUN_IP:3000 healthy (compose on run node) |"
  echo "| langfuse keys | pre-provisioned project peer-comm (pk in state.env) |"
  echo "| oss pvc | pvc-dcode-output Bound |"
  echo; echo "**STAGE3B PASSED**"
} > "$CK/stage3b.md"
say "STAGE3B PASSED"