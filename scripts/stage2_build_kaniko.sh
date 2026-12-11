#!/usr/bin/env bash
# Stage 2b (fallback path, deviations D1): build the target image on a cloud
# CPU node with kaniko, context = the GitHub repo (same content ACR would
# clone), push to the SAME target repo:tag the specified path would produce.
#
# Runs on the dcode-build-np node (scaled to 1 here, back to 0 at the end).
# The kaniko executor image itself is pulled by containerd on the node.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
RG="${RG:-rg-aek7k4kwkrgx43i}"
ACR_USER="${ACR_USER:-aliyun0806965638}"
ACR_PASS="${ACR_PASS:-test-nkj1}"
REG_PUBLIC="test-acr-business-registry.cn-shanghai.cr.aliyuncs.com"
REG_VPC="test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com"
TARGET_REPO="test-llm-compressor/repo-dcode"
GITHUB_REPO="${GITHUB_REPO:-liutiegen/test-dcode}"
BRANCH="${BRANCH:-main}"
DOCKERFILE="${DOCKERFILE:-deploy/Dockerfile}"
TAG="${TAG:-dcode-$(date +%m%d%H%M)}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"; STATE="$ART/state.env"
load(){ grep "^$1=" "$STATE" 2>/dev/null | tail -1 | cut -d= -f2-; }
save(){ grep -q "^$1=" "$STATE" 2>/dev/null && sed -i "s|^$1=.*|$1=$2|" "$STATE" || echo "$1=$2" >> "$STATE"; }
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage2-kaniko] FAILED: $*"; exit 1; }
CLUSTER_ID=$(load CLUSTER_ID); KC=$(load KUBECONFIG_PATH); POOL_BUILD=$(load POOL_BUILD)
[[ -n "$CLUSTER_ID" && -n "$KC" && -n "$POOL_BUILD" ]] || die "stage3a must run first"
K(){ kubectl --kubeconfig "$KC" "$@"; }

say "1. source tree pushed (build reads GitHub; wheel built inside)"
cd "$ROOT"
git add .gitignore .env.example __init__.py _protocol.py agents.py benchmark coordinator.py \
        example.py k8s langgraph.json launch.py observability.py provenance.py pyproject.toml \
        scripts tests_peer_comm.py trajectory.py worker.py deploy/Dockerfile deploy/langgraph.json \
        deploy/.gitignore docs 2>/dev/null
git commit -q -m "build: source context for $TAG" 2>/dev/null || true
git push -q origin "$BRANCH" || die "git push failed"
HEAD=$(git rev-parse HEAD)
[[ "$(git ls-remote "https://github.com/$GITHUB_REPO" "refs/heads/$BRANCH" | cut -f1)" == "$HEAD" ]] || die "remote HEAD mismatch"

say "2. build pool at 1 node (scale only if currently 0)"
CUR=$(aliyun cs describe-cluster-node-pool-detail --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" \
      --region "$REGION" 2>/dev/null | jq -r '.status.total_nodes // 0')
if [[ "$CUR" == "0" ]]; then
  OUT=$(aliyun cs scale-cluster-node-pool --cluster-id "$CLUSTER_ID" --nodepool-id "$POOL_BUILD" --count 1 --region "$REGION" 2>&1)
  TASK=$(echo "$OUT" | jq -r '.task_id // empty')
  [[ -n "$TASK" ]] || die "scale failed: $(echo "$OUT" | head -c 300)"
  bash "$ROOT/scripts/lib/WaitTask.sh" \
    --repeat-command "aliyun cs describe-task-info --task-id $TASK --region $REGION" \
    --condition '"state": *"fail"|"state": *"success"' --poll-interval 20 --max-time 1800 \
    > "$ART/scale_build_task.json" 2>&1 || die "scale task failed"
  grep -q '"state": *"success"' "$ART/scale_build_task.json" || die "scale not success"
fi
NODE=""
for i in $(seq 1 40); do
  NODE=$(K get nodes -l alibabacloud.com/nodepool-id="$POOL_BUILD" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
  [[ -n "$NODE" ]] && K get node "$NODE" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' | grep -q True && break
  NODE=""; sleep 15
done
[[ -n "$NODE" ]] || die "no ready build node"
save BUILD_NODE "$NODE"; echo "  node $NODE"

say "3. kaniko build Job (context: GitHub tarball of $HEAD)"
AUTH=$(printf '%s:%s' "$ACR_USER" "$ACR_PASS" | base64 -w0)
DOCKERCFG=$(printf '{"auths":{"%s":{"auth":"%s"},"%s":{"auth":"%s"}}}' "$REG_VPC" "$AUTH" "$REG_PUBLIC" "$AUTH")
K apply -f "$ROOT/k8s/00_namespace.yaml" >/dev/null
K -n dcode create secret generic acr-cred --type=kubernetes.io/dockerconfigjson \
  --from-literal=.dockerconfigjson="$DOCKERCFG" --dry-run=client -o yaml | K apply -f - >/dev/null
GH_TOKEN=$(gh auth token)
K -n dcode create secret generic gh-cred --from-literal=token="$GH_TOKEN" \
  --dry-run=client -o yaml | K apply -f - >/dev/null

# Presigned internal-endpoint URL for the staged CPython tarball (bucket
# blocks public ACLs; signature covers host+path so it works from the VPC).
PY314_URL=$(ossutil sign oss://bucket-dcode/inputs/cpython-3.14.9-x86_64-linux.tar.gz \
  --timeout 86400 --region "$REGION" --endpoint oss-cn-shanghai-internal.aliyuncs.com 2>/dev/null | head -1)
[[ "$PY314_URL" == http* ]] || die "cannot presign py314 tarball URL"

# kaniko executor image pulled from the DaoCloud gcr mirror (the account's
# artifact-subscription rules only reach docker.m.daocloud.io/nvcr.io and
# cannot mirror gcr.io; the mirror is directly pullable from the node).
# Context = codeload tarball of the pushed GitHub commit — exactly the tree
# the specified ACR-build path would clone.
cat > "$ART/kaniko_job.yaml" <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: dcode-kaniko-$TAG
  namespace: dcode
spec:
  backoffLimit: 1
  ttlSecondsAfterFinished: 3600
  template:
    spec:
      restartPolicy: Never
      nodeSelector: {alibabacloud.com/nodepool-id: "$POOL_BUILD"}
      initContainers:
        - name: fetch-context
          image: gcr.m.daocloud.io/kaniko-project/executor:v1.23.2-debug
          command: ["/busybox/sh","-c"]
          args:
            - |
              set -e
              wget -q --header "Authorization: token \$GH_TOKEN" \
                -O /workspace/src.tar.gz \
                "https://codeload.github.com/$GITHUB_REPO/tar.gz/$HEAD"
              mkdir -p /workspace/context
              tar xzf /workspace/src.tar.gz -C /workspace/context --strip-components=1
              ls /workspace/context
          env:
            - name: GH_TOKEN
              valueFrom: {secretKeyRef: {name: gh-cred, key: token}}
          volumeMounts: [{name: workspace, mountPath: /workspace}]
      containers:
        - name: kaniko
          image: gcr.m.daocloud.io/kaniko-project/executor:v1.23.2
          args:
            - --context=dir:///workspace/context
            - --dockerfile=$DOCKERFILE
            - --destination=$REG_VPC/$TARGET_REPO:$TAG
            - --build-arg=PY314_URL=$PY314_URL
            - --cache=false
            - --verbosity=info
          volumeMounts:
            - {name: workspace, mountPath: /workspace}
            - {name: docker-cred, mountPath: /kaniko/.docker}
      volumes:
        - name: workspace
          emptyDir: {}
        - name: docker-cred
          secret:
            secretName: acr-cred
            items: [{key: .dockerconfigjson, path: config.json}]
EOF
K apply -f "$ART/kaniko_job.yaml" || die "cannot create kaniko job"

say "4. wait for build (job-level status; log tail on failure)"
ST=""
for i in $(seq 1 320); do
  ST=$(K -n dcode get job "dcode-kaniko-$TAG" -o jsonpath='{.status.succeeded}' 2>/dev/null)
  FA=$(K -n dcode get job "dcode-kaniko-$TAG" -o jsonpath='{.status.failed}' 2>/dev/null)
  BL=$(K -n dcode get job "dcode-kaniko-$TAG" -o jsonpath='{.spec.backoffLimit}' 2>/dev/null)
  [[ "$ST" == "1" ]] && { ST=Succeeded; break; }
  if [[ -n "$FA" && "$FA" -gt "${BL:-1}" ]]; then ST=Failed; break; fi
  sleep 15
done
K -n dcode logs job/"dcode-kaniko-$TAG" --all-containers --tail=200 > "$ART/kaniko_log.txt" 2>&1
[[ "$ST" == "Succeeded" ]] || { tail -40 "$ART/kaniko_log.txt"; die "kaniko build ${ST:-timeout}"; }

say "5. verify tag in ACR"
DIGEST=""
for i in 1 2 3 4 5; do
  DIGEST=$(aliyun cr list-repo-tag --instance-id cri-49hkfmbw85y3jjt4 --repo-id crr-ktde2nqcb0eqhfl3 \
           --region "$REGION" --page-size 100 2>/dev/null | jq -r --arg t "$TAG" '.Images[]?|select(.Tag==$t)|.Digest' | head -1)
  [[ -n "$DIGEST" ]] && break; sleep 8
done
[[ -n "$DIGEST" ]] || die "tag $TAG absent after kaniko push"
echo "$TAG" > "$ART/image_tag.txt"; save IMAGE_TAG "$TAG"; save IMAGE_DIGEST "$DIGEST"
{
  echo "# Checklist - stage2 (kaniko cloud build, fallback D1)"; echo
  echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| github commit | $HEAD |"
  echo "| dockerfile | $DOCKERFILE |"
  echo "| image (vpc) | $REG_VPC/$TARGET_REPO:$TAG |"
  echo "| image (public) | $REG_PUBLIC/$TARGET_REPO:$TAG |"
  echo "| digest | $DIGEST |"
  echo "| build node | $NODE (CPU, pool $POOL_BUILD) |"
  echo; echo "**STAGE2 PASSED**"
} > "$CK/stage2.md"
say "STAGE2 PASSED tag=$TAG digest=$DIGEST"