#!/usr/bin/env bash
# RECON experiment on the cloud run node (3 arms: rag / nop / peer).
# Reuses the stage3e topology: stock dcode main agent in a hostNetwork pod,
# per-mission local langgraph dev servers started by the runner itself.
# Dataset + new benchmark code are kubectl-cp'd into the pod (image unchanged).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
REG_VPC="test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com"
TARGET_REPO="test-llm-compressor/repo-dcode"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/recon] FAILED: $*"; exit 1; }
KC=$(load KUBECONFIG_PATH); TAG=$(load IMAGE_TAG)
[[ -n "$KC" && -n "$TAG" ]] || die "stage3b must run first"
K(){ kubectl --kubeconfig "$KC" "$@"; }
STAMP=$(date +%m%d%H%M); save RECON_STAMP "$STAMP"

SVC_IP=$(K -n dcode get svc dcode-subagents -o jsonpath='{.spec.clusterIP}')
[[ -n "$SVC_IP" ]] || die "no subagents service IP"
mkdir -p "$ART/dcode_home"
cat > "$ART/dcode_home/config.toml" <<EOF
[models]
recent = "openai:qwen4-max"

[models.providers.openai]
models = ["qwen4-max"]
api_key_env = "OPENAI_API_KEY"
base_url = "https://llm-dnrau7jbwsz0h5hg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
enabled = true

[agents]
recent = "agent"

[startup]
recent = "yolo"
mode = "yolo"

[shell]
allow_list = "all"

[async_subagents.coder]
description = "Analyst agent: reasons over investigation-case evidence and produces the final structured answer."
graph_id = "coder"
url = "http://$SVC_IP:2024"

[async_subagents.researcher]
description = "Evidence researcher: searches the investigation case file and extracts relevant log entries."
graph_id = "researcher"
url = "http://$SVC_IP:2024"
EOF
K -n dcode create configmap dcode-config --from-file=config.toml="$ART/dcode_home/config.toml" \
  --dry-run=client -o yaml | K apply -f - >/dev/null

cat > "$ART/recon_pod.yaml" <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: dcode-main
  namespace: dcode
  labels: {app: dcode-main}
spec:
  restartPolicy: Never
  hostNetwork: true
  dnsPolicy: ClusterFirstWithHostNet
  nodeSelector: {dcode-role: run}
  imagePullSecrets: [{name: acr-cred}]
  containers:
    - name: main
      image: $REG_VPC/$TARGET_REPO:$TAG
      imagePullPolicy: IfNotPresent
      command: ["sleep", "infinity"]
      envFrom: [{secretRef: {name: dcode-env}}]
      env:
        - {name: LANGFUSE_HOST, value: "http://127.0.0.1:3000"}
        - {name: TRAJECTORY_DIR, value: /data/out/runs/$STAMP/trajectories}
        - {name: PEER_WORKSPACE_ROOT, value: /data/workspaces}
        - {name: PEER_SUBAGENT_SERVER_URL, value: "http://$SVC_IP:2024"}
        - {name: RECON_DATA_DIR, value: /app/recon/dataset}
        - {name: RECON_CASE_FILE, value: /app/recon/dataset/crime/case_1/case_file.txt}
        - {name: HOME, value: /root}
        - {name: PATH, value: "/opt/venv314/bin:/opt/venv312/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
        - {name: IS_SANDBOX, value: "1"}
      volumeMounts:
        - {name: out, mountPath: /data/out}
        - {name: work, mountPath: /data/workspaces}
        - {name: dcode-home, mountPath: /root/.deepagents}
        - {name: dcode-config, mountPath: /root/.deepagents/config.toml, subPath: config.toml}
      resources:
        requests: {cpu: "1", memory: 2Gi}
        limits: {cpu: "3", memory: 6Gi}
  volumes:
    - name: out
      persistentVolumeClaim: {claimName: pvc-dcode-output}
    - name: work
      emptyDir: {}
    - name: dcode-home
      emptyDir: {}
    - name: dcode-config
      configMap: {name: dcode-config}
EOF
K -n dcode delete pod dcode-main --ignore-not-found --wait=true >/dev/null 2>&1
K apply -f "$ART/recon_pod.yaml" >/dev/null || die "main pod apply"
for i in $(seq 1 60); do
  PH=$(K -n dcode get pod dcode-main -o jsonpath='{.status.phase}' 2>/dev/null)
  [[ "$PH" == "Running" ]] && break; sleep 5
done
[[ "$PH" == "Running" ]] || { K -n dcode describe pod dcode-main | tail -20; die "main pod not running"; }
KEX(){ K -n dcode exec dcode-main -- bash -c "$1"; }

say "1. ship dataset + new benchmark code into the pod"
K -n dcode exec dcode-main -- mkdir -p /app/recon/dataset/crime/case_1 /app/benchmark
K -n dcode cp "$ROOT/recon/dataset/crime/case_1/case_file.txt" dcode-main:/app/recon/dataset/crime/case_1/case_file.txt
K -n dcode cp "$ROOT/recon/dataset/crime/case_1/questions.json" dcode-main:/app/recon/dataset/crime/case_1/questions.json
for f in __init__.py runner.py tasks.py recon_data.py recon_runner.py; do
  K -n dcode cp "$ROOT/benchmark/$f" "dcode-main:/app/benchmark/$f"
done
KEX 'cd /app && python -c "
from benchmark import recon_data as rd
qs = rd.sample_questions()
cf,_ = rd.load_case()
print(\"dataset ok:\", len(qs), \"questions,\", len(cf), \"chars\")
"' || die "dataset check in pod"

say "2. environment check"
KEX 'dcode --version && python -V && curl -fsS http://'"$SVC_IP"':2024/ok && echo && curl -fsS http://127.0.0.1:3000/api/public/health' \
  > "$ART/recon_env_check.log" 2>&1 || { cat "$ART/recon_env_check.log"; die "env check"; }
cat "$ART/recon_env_check.log"

say "3. RECON experiment (18 questions x 3 arms; detached in pod)"
# Detach inside the pod so an apiserver websocket drop cannot kill the run
# (lesson from run 12112146). Poll the log from here.
KEX 'mkdir -p /data/out/runs/'"$STAMP"' && cd /app && nohup python -m benchmark.recon_runner \
  --arms rag,nop,peer --per-type 3 --seed 42 --timeout 1800 --max-turns 200 \
  --out /data/out/runs/'"$STAMP"'/recon_results.json \
  --results-dir /data/out/runs/'"$STAMP"'/recon_runs \
  > /data/out/runs/'"$STAMP"'/recon_run.log 2>&1 & echo RECON_STARTED pid=$!'
say "poll with: kubectl --kubeconfig $KC -n dcode exec dcode-main -- tail -20 /data/out/runs/$STAMP/recon_run.log"