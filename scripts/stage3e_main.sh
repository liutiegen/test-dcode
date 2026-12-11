#!/usr/bin/env bash
# Stage 3e: run the MAIN agent (stock dcode) + benchmark ON the cloud run node.
#
# Topology (everything cloud-side):
#   subagent server : k8s Deployment dcode-subagents:2024 (langgraph dev)
#   langfuse        : docker compose on the run node, :3000
#   main agent      : `dcode -n "<mission>" -S all ... -q` inside a privileged
#                     pod on the SAME run node, hostNetwork, using the image's
#                     /opt/venv314 (dcode needs py>=3.14; node OS has 3.12).
#                     hostNetwork => reaches langfuse at 127.0.0.1:3000 and the
#                     subagents Service via ClusterIP.
#
# Runs, in order:
#   1. smoke mission  — delegation + CLI ops + one peer exchange (must pass)
#   2. benchmark      — benchmark.runner inside the pod, both arms, all tasks
#   3. provenance     — provenance.py over the trajectory dir
# Outputs land on the OSS PVC (/data/out) => oss://bucket-dcode/runs/...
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
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage3e] FAILED: $*"; exit 1; }
KC=$(load KUBECONFIG_PATH); TAG=$(load IMAGE_TAG)
[[ -n "$KC" && -n "$TAG" ]] || die "stage3b must run first"
K(){ kubectl --kubeconfig "$KC" "$@"; }
STAMP=$(date +%m%d%H%M); save RUN_STAMP "$STAMP"

# --- dcode config (mounted into the pod as /root/.deepagents/config.toml) ----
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
description = "Coding agent: implements, refactors, and tests code with its execute/file tools. Can ask the researcher for facts via peer communication."
graph_id = "coder"
url = "http://$SVC_IP:2024"

[async_subagents.researcher]
description = "Research agent: gathers facts, API specs, and design references (web search + curl). Can ask the coder about implementation details."
graph_id = "researcher"
url = "http://$SVC_IP:2024"
EOF
K -n dcode create configmap dcode-config --from-file=config.toml="$ART/dcode_home/config.toml" \
  --dry-run=client -o yaml | K apply -f - >/dev/null

# --- pod ----------------------------------------------------------------------
cat > "$ART/main_pod.yaml" <<EOF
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
K apply -f "$ART/main_pod.yaml" >/dev/null || die "main pod apply"
for i in $(seq 1 60); do
  PH=$(K -n dcode get pod dcode-main -o jsonpath='{.status.phase}' 2>/dev/null)
  [[ "$PH" == "Running" ]] && break; sleep 5
done
[[ "$PH" == "Running" ]] || { K -n dcode describe pod dcode-main | tail -20; die "main pod not running"; }
KEX(){ K -n dcode exec dcode-main -- bash -c "$1"; }

say "1. main-agent environment check"
KEX 'dcode --version && python -V && curl -fsS http://'"$SVC_IP"':2024/ok && echo && curl -fsS http://127.0.0.1:3000/api/public/health' \
  > "$ART/main_env_check.log" 2>&1 || { cat "$ART/main_env_check.log"; die "main env check"; }
cat "$ART/main_env_check.log"

say "2. smoke mission (delegation + CLI + peer exchange)"
KEX 'mkdir -p /data/out/runs/'"$STAMP"' && cd /app && dcode -n "You are the coordinator of a smoke-test mission.
1. start_async_task agent_name=researcher description: Run a shell command (uname -a) with your execute tool and write the output to env_report.txt. Then finish with the kernel name.
2. start_async_task agent_name=coder description: Ask the researcher (request_peer_comm) which kernel the environment runs. Wait for the answer, then write kernel.txt containing the kernel name and verify with execute (cat kernel.txt). Finish with the kernel name.
While any task is running/pending KEEP TAKING TURNS: alternate execute sleep 15 with list_async_tasks / check_async_task. Relay any [COORDINATION REQUEST ...] blocks verbatim with update_async_task exactly as instructed; never answer peer questions yourself. When BOTH tasks are terminal, give your final answer: SMOKE MISSION COMPLETE plus both statuses." -S all --max-turns 120 --timeout 1500 -q' \
  > "$ART/smoke_dcode.log" 2>&1
SMOKE_RC=$?
tail -5 "$ART/smoke_dcode.log"
[[ $SMOKE_RC -eq 0 ]] || die "smoke mission rc=$SMOKE_RC (artifacts/smoke_dcode.log)"
grep -q "SMOKE MISSION COMPLETE" "$ART/smoke_dcode.log" || die "smoke mission did not complete"

say "3. benchmark (both arms, all tasks; runner restarts its own server per arm)"
# the k8s subagent server holds port 2024 only inside its own pod netns; the
# runner (hostNetwork) starts a local server per arm on 127.0.0.1:2024.
KEX 'cd /app && python -m benchmark.runner --arms peer,baseline --tasks all --timeout 1500 --max-turns 200 --out /data/out/runs/'"$STAMP"'/benchmark_results.json --results-dir /data/out/runs/'"$STAMP"'/benchmark_runs' \
  > "$ART/benchmark_run.log" 2>&1
BENCH_RC=$?
tail -20 "$ART/benchmark_run.log"
[[ $BENCH_RC -eq 0 ]] || die "benchmark rc=$BENCH_RC (artifacts/benchmark_run.log)"

say "4. provenance report"
KEX 'cd /app && python -m deepagents_peer_comm.provenance --dir /data/out/runs/'"$STAMP"'/trajectories --out /data/out/runs/'"$STAMP"'/provenance.json --md /data/out/runs/'"$STAMP"'/provenance.md' \
  > "$ART/provenance_run.log" 2>&1 || { cat "$ART/provenance_run.log"; die "provenance"; }
tail -3 "$ART/provenance_run.log"

{
  echo "# Checklist - stage3e (cloud run)"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| main agent | stock dcode (image $TAG, pod dcode-main, hostNetwork) |"
  echo "| subagents | langgraph dev @ $SVC_IP:2024 (coder, researcher) |"
  echo "| langfuse | http://127.0.0.1:3000 on run node |"
  echo "| smoke mission | SMOKE MISSION COMPLETE |"
  echo "| benchmark | rc=0, results on oss://bucket-dcode/runs/$STAMP/ |"
  echo "| provenance | provenance.json/md on OSS |"
  echo; echo "**STAGE3E PASSED**"
} > "$CK/stage3e.md"
say "STAGE3E PASSED (outputs: oss://bucket-dcode/runs/$STAMP/)"