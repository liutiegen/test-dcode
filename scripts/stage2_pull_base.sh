#!/usr/bin/env bash
# Stage 2a: pull the base image into ACR via artifact subscription (strategy.pull_base_image).
# Source must exist in an existing rule's SourceDomain (available_source_registry).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
INSTANCE="${INSTANCE:-cri-49hkfmbw85y3jjt4}"
NS="${NS:-test-llm-compressor}"
REPO="${REPO:-repo-dcode}"
REPO_ID="${REPO_ID:-crr-ktde2nqcb0eqhfl3}"
SRC_DOMAIN="${SRC_DOMAIN:-docker.m.daocloud.io}"
SRC_NS="${SRC_NS:-nvidia}"
SRC_REPO="${SRC_REPO:-cuda}"
BASE_TAG="${BASE_TAG:-12.8.1-cudnn-runtime-ubuntu24.04}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
NOTIFY="$ROOT/scripts/lib/notify.sh"
say(){ printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\033[31mFAIL: %s\033[0m\n' "$*" >&2; bash "$NOTIFY" "[dcode/stage2a] FAILED: $*"; exit 1; }

say "1. find an existing rule whose SourceDomain is in available_source_registry"
RULES=$(aliyun cr list-artifact-subscription-rule --instance-id "$INSTANCE" --region "$REGION" 2>&1)
echo "$RULES" > "$ART/subscription_rules.json"
# available_source_registry: docker.m.daocloud.io (nvcr.io rule also mirrors nvidia/cuda
# successfully; the daocloud CUSTOM rule currently fails its source check with
# CHECK_FAILED/INTERNAL_ERROR, so either rule whose source hosts nvidia/cuda is usable).
RULE_ID=$(echo "$RULES" | jq -r --arg d "$SRC_DOMAIN" '[.Rules[]?|select(.SourceDomain==$d)]|.[0].RuleId // empty')
if [[ -z "$RULE_ID" ]]; then
  RULE_ID=$(echo "$RULES" | jq -r '[.Rules[]?|select(.SourceRepoName=="cuda")]|.[0].RuleId // empty')
fi
[[ -n "$RULE_ID" ]] || die "no usable subscription rule; manual handling required"
echo "  rule $RULE_ID (src=$(echo "$RULES" | jq -r --arg r "$RULE_ID" '.Rules[]|select(.RuleId==$r)|.SourceDomain'))"

say "2. already mirrored? skip if tag exists"
HAVE=$(aliyun cr list-repo-tag --instance-id "$INSTANCE" --repo-id "$REPO_ID" --region "$REGION" --page-size 100 2>/dev/null \
       | jq -r --arg t "$BASE_TAG" '[.Images[]?|select(.Tag==$t)]|length')
if [[ "${HAVE:-0}" -ge 1 ]]; then
  echo "  base tag $BASE_TAG already in $NS/$REPO — nothing to do"
else
  say "3. update rule -> $NS/$REPO:$BASE_TAG and create subscription task"
  aliyun cr update-artifact-subscription-rule --rule-id "$RULE_ID" \
    --source-namespace-name "$SRC_NS" --source-repo-name "$SRC_REPO" \
    --instance-id "$INSTANCE" --namespace-name "$NS" --repo-name "$REPO" \
    --tag-regexp "$BASE_TAG" --tag-count 1 --override true --platform linux/amd64 \
    --region "$REGION" > "$ART/subscription_update.json" 2>&1 \
    || die "update rule failed: $(head -c 300 "$ART/subscription_update.json")"
  TASK=$(aliyun cr create-artifact-subscription-task --instance-id "$INSTANCE" --rule-id "$RULE_ID" --region "$REGION" 2>&1)
  echo "$TASK" > "$ART/subscription_task.json"
  TASK_ID=$(echo "$TASK" | jq -r '.TaskId // empty')
  [[ -n "$TASK_ID" ]] || die "no TaskId: $(echo "$TASK" | head -c 300)"
  echo "  subscription task $TASK_ID"

  say "4. wait for COMPLETED + TaskResult"
  bash "$ROOT/scripts/lib/RunCommandUntilOutput.sh" \
    --repeat-command "aliyun cr get-artifact-subscription-task --instance-id $INSTANCE --task-id $TASK_ID --region $REGION" \
    --poll-interval 60 --max-time 7200 \
    --condition 'echo "$lastOutput" | grep -q "\"TaskStatus\": \"COMPLETED\"" && echo "$lastOutput" | grep -q "\"TaskResult\""' \
    > "$ART/subscription_result.json" 2>"$ART/subscription_wait.log" \
    || die "subscription task wait failed; see artifacts/subscription_wait.log"
  grep -q '"TaskResult": "SUCCESS"' "$ART/subscription_result.json" \
    || die "subscription did not SUCCEED: $(jq -c '{TaskStatus,TaskResult}' "$ART/subscription_result.json" 2>/dev/null)"
fi

say "5. verify tag present"
for i in 1 2 3 4 5; do
  DIGEST=$(aliyun cr list-repo-tag --instance-id "$INSTANCE" --repo-id "$REPO_ID" --region "$REGION" --page-size 100 2>/dev/null \
           | jq -r --arg t "$BASE_TAG" '.Images[]?|select(.Tag==$t)|.Digest' | head -1)
  [[ -n "$DIGEST" ]] && break; sleep 6
done
[[ -n "$DIGEST" ]] || die "base tag $BASE_TAG still absent"
{
  echo "# Checklist - stage2a (base image pull)"
  echo; echo "generated: $(date -u +%FT%TZ)"; echo
  echo "| item | value |"; echo "|---|---|"
  echo "| rule | $RULE_ID |"
  echo "| source | $SRC_DOMAIN/$SRC_NS/$SRC_REPO:$BASE_TAG |"
  echo "| target | $NS/$REPO:$BASE_TAG |"
  echo "| digest | $DIGEST |"
  echo; echo "**STAGE2A PASSED**"
} > "$CK/stage2a.md"
echo "BASE_DIGEST=$DIGEST" >> "$ART/state.env"
say "STAGE2A PASSED"