#!/usr/bin/env bash
# Stage 2b (specified path): build the target image in ACR from the bound GitHub repo.
# Requires the ACR repo to be bound to github.com/liutiegen/test-dcode
# (pre_check). If binding is missing this exits 1 — use stage2_build_kaniko.sh
# (equivalent cloud-build fallback, see checklists/deviations.md D1).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
INSTANCE="${INSTANCE:-cri-49hkfmbw85y3jjt4}"
REPO_ID="${REPO_ID:-crr-ktde2nqcb0eqhfl3}"
GITHUB_REPO="${GITHUB_REPO:-liutiegen/test-dcode}"
BRANCH="${BRANCH:-main}"
DOCKERFILE="${DOCKERFILE:-deploy/Dockerfile}"
TAG="${TAG:-dcode-$(date +%m%d%H%M)}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage2] FAILED: $*"; exit 1; }

say "1. binding + tree pushed"
BIND=$(aliyun cr get-repo-source-code-repo --instance-id "$INSTANCE" --repo-id "$REPO_ID" --region "$REGION" 2>&1)
[[ "$(echo "$BIND" | jq -r '.CodeRepoName // ""')" == "test-dcode" ]] || die "repo not bound to $GITHUB_REPO (pre_check)"
cd "$ROOT"
LOCAL_HEAD=$(git rev-parse HEAD); REMOTE_HEAD=$(git ls-remote "https://github.com/$GITHUB_REPO" "refs/heads/$BRANCH" | cut -f1)
[[ "$LOCAL_HEAD" == "$REMOTE_HEAD" ]] || die "local HEAD != remote; push first"
[[ -z "$(git status --porcelain)" ]] || die "uncommitted changes"

say "2. build rule + trigger"
RULE=$(aliyun cr create-repo-build-rule --instance-id "$INSTANCE" --repo-id "$REPO_ID" \
  --dockerfile-location / --dockerfile-name "$DOCKERFILE" --push-type GIT_BRANCH --push-name "$BRANCH" \
  --image-tag "$TAG" --platforms linux/amd64 --region "$REGION" 2>&1)
RULE_ID=$(echo "$RULE" | jq -r '.BuildRuleId // empty'); [[ -n "$RULE_ID" ]] || die "no BuildRuleId: $(echo "$RULE"|head -c 300)"
REC=$(aliyun cr create-build-record-by-rule --instance-id "$INSTANCE" --repo-id "$REPO_ID" --build-rule-id "$RULE_ID" --region "$REGION" 2>&1)
REC_ID=$(echo "$REC" | jq -r '.BuildRecordId // empty'); [[ -n "$REC_ID" ]] || die "no BuildRecordId: $(echo "$REC"|head -c 300)"
echo "  rule=$RULE_ID record=$REC_ID tag=$TAG"

say "3. wait for build"
bash "$ROOT/scripts/wait_build.sh" --instance-id "$INSTANCE" --repo-id "$REPO_ID" \
  --build-record-id "$REC_ID" --region "$REGION" --poll-interval 30 --max-time 7200 || {
  OFFSET=$(bash "$ROOT/scripts/lib/FindLastValidOffset.sh" --InstanceId "$INSTANCE" --RepoId "$REPO_ID" \
           --BuildRecordId "$REC_ID" --Region "$REGION" 2>/dev/null | grep -oE 'Last valid offset \(n\): [0-9]+' | grep -oE '[0-9]+$')
  [[ -n "${OFFSET:-}" ]] && aliyun cr list-repo-build-record-log --instance-id "$INSTANCE" --repo-id "$REPO_ID" \
    --build-record-id "$REC_ID" --offset "$OFFSET" --region "$REGION" > "$ART/build_log_tail.json" 2>&1
  die "build failed; see artifacts/build_log_tail.json"
}
DIGEST=$(aliyun cr list-repo-tag --instance-id "$INSTANCE" --repo-id "$REPO_ID" --region "$REGION" --page-size 100 2>/dev/null \
         | jq -r --arg t "$TAG" '.Images[]?|select(.Tag==$t)|.Digest' | head -1)
[[ -n "$DIGEST" ]] || die "tag $TAG absent after build"
echo "$TAG" > "$ART/image_tag.txt"
{
  echo "# Checklist - stage2 (ACR build)"; echo; echo "| item | value |"; echo "|---|---|"
  echo "| commit | $LOCAL_HEAD |"; echo "| tag | $TAG |"; echo "| digest | $DIGEST |"
  echo "| image (vpc) | test-acr-business-registry-vpc.$REGION.cr.aliyuncs.com/test-llm-compressor/repo-dcode:$TAG |"
  echo; echo "**STAGE2 PASSED**"
} > "$CK/stage2.md"
say "STAGE2 PASSED: tag=$TAG"