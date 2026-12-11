#!/usr/bin/env bash
# Stage 0: environment / resources / pre-checks. READ-ONLY, no spend.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REGION="${REGION:-cn-shanghai}"
RG="${RG:-rg-aek7k4kwkrgx43i}"
RG_NAME="${RG_NAME:-rg-dcode-test}"
ACR_INSTANCE="${ACR_INSTANCE:-cri-49hkfmbw85y3jjt4}"
ACR_REPO_ID="${ACR_REPO_ID:-crr-ktde2nqcb0eqhfl3}"
OSS_BUCKET="${OSS_BUCKET:-bucket-dcode}"
GITHUB_REPO="${GITHUB_REPO:-liutiegen/test-dcode}"
ART="$ROOT/artifacts"; CK="$ROOT/checklists"; mkdir -p "$ART" "$CK" "$ROOT/logs"
MD="$CK/stage0.md"

PASS=0; FAIL=0; WARN=0
say()  { printf '\n\033[36m== %s ==\033[0m\n' "$*"; }
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; echo "- PASS | $*" >> "$MD"; PASS=$((PASS+1)); }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; echo "- **FAIL** | $*" >> "$MD"; FAIL=$((FAIL+1)); }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$*"; echo "- WARN | $*" >> "$MD"; WARN=$((WARN+1)); }

{
  echo "# Checklist - stage0 (environment / resources / pre-checks)"
  echo
  echo "generated: $(date -u +%FT%TZ)"
  echo
  echo "## necessary_cli_tools"
  echo
} > "$MD"

say "1. required CLI tools"
for t in git uv ossutil gh aliyun kubectl jq bc openssl curl ssh scp docker; do
  if command -v "$t" >/dev/null 2>&1; then ok "cli: $t"; else
    if [[ "$t" == "docker" ]]; then warn "cli: docker absent locally (builds happen in ACR cloud; not required)";
    else bad "cli: $t missing"; fi
  fi
done
[[ -x "$ROOT/.venv/bin/python" ]] && ok "project venv (.venv, python 3.12)" || bad "project venv missing"
command -v dcode >/dev/null 2>&1 && ok "dcode ($(dcode --version 2>/dev/null | head -1))" || bad "dcode missing"

say "2. aliyun credential + resource group + balance"
aliyun sts GetCallerIdentity >/dev/null 2>&1 && ok "aliyun identity usable" || bad "aliyun credentials not usable"
RGOUT=$(aliyun resourcemanager get-resource-group --resource-group-id "$RG" 2>&1)
if echo "$RGOUT" | jq -e '.ResourceGroup.Status == "OK"' >/dev/null 2>&1; then
  ok "resource group $RG ($(echo "$RGOUT" | jq -r '.ResourceGroup.DisplayName'))"
else
  bad "resource group $RG not OK"
fi
BAL=$(aliyun bssopenapi query-account-balance 2>/dev/null | jq -r '.Data.AvailableAmount // ""')
if [[ -n "$BAL" ]] && awk "BEGIN{exit !($BAL > 30)}"; then ok "balance $BAL CNY"; else warn "balance ${BAL:-unknown} CNY"; fi

say "3. pre_check: GitHub repo + ACR repo + binding (user-provisioned)"
gh repo view "$GITHUB_REPO" >/dev/null 2>&1 && ok "github repo $GITHUB_REPO reachable" || bad "github repo $GITHUB_REPO not reachable"
REPO=$(aliyun cr get-repository --instance-id "$ACR_INSTANCE" --repo-id "$ACR_REPO_ID" --region "$REGION" 2>&1)
if echo "$REPO" | jq -e '.IsSuccess == true' >/dev/null 2>&1; then
  ok "acr repo $(echo "$REPO" | jq -r '.RepoNamespaceName + "/" + .RepoName') ($ACR_REPO_ID)"
else
  bad "acr repo $ACR_REPO_ID missing"
fi
BIND=$(aliyun cr get-repo-source-code-repo --instance-id "$ACR_INSTANCE" --repo-id "$ACR_REPO_ID" --region "$REGION" 2>&1)
if [[ "$(echo "$BIND" | jq -r '.CodeRepoName // ""')" == "test-dcode" ]]; then
  ok "source binding: $(echo "$BIND" | jq -r '.CodeRepoDomain + "/" + .CodeRepoNamespaceName + "/" + .CodeRepoName')"
else
  bad "ACR repo not bound to github.com/$GITHUB_REPO: $(echo "$BIND" | jq -r '.Code // .Message // "?"' 2>/dev/null)"
fi

say "4. available_source_registry in artifact-subscription rules"
RULES=$(aliyun cr list-artifact-subscription-rule --instance-id "$ACR_INSTANCE" --region "$REGION" 2>&1)
echo "$RULES" | jq -r '.Rules[]? | "    rule=\(.RuleId) src=\(.SourceDomain)/\(.SourceNamespaceName)/\(.SourceRepoName)"'
if echo "$RULES" | jq -e '[.Rules[]?|select(.SourceDomain=="docker.m.daocloud.io")]|length>=1' >/dev/null 2>&1; then
  ok "subscription rule with source docker.m.daocloud.io exists"
else
  bad "no rule with source docker.m.daocloud.io"
fi

say "5. base image tag in target repo"
BASE_TAG="${BASE_TAG:-12.8.1-cudnn-runtime-ubuntu24.04}"
TAGS=$(aliyun cr list-repo-tag --instance-id "$ACR_INSTANCE" --repo-id "$ACR_REPO_ID" --region "$REGION" --page-size 100 2>&1)
if echo "$TAGS" | jq -e --arg t "$BASE_TAG" '[.Images[]?|select(.Tag==$t)]|length>=1' >/dev/null 2>&1; then
  ok "base tag $BASE_TAG present in target repo"
else
  warn "base tag $BASE_TAG absent; stage2 pull step must fetch it"
fi

say "6. OSS output bucket"
if ossutil ls "oss://$OSS_BUCKET/" >/dev/null 2>&1; then
  ok "OSS bucket $OSS_BUCKET reachable"
else
  bad "OSS bucket $OSS_BUCKET not reachable (NoSuchBucket? user must create it, or approve autocreate)"
fi
[[ -s ~/.ossutilconfig ]] && ok "~/.ossutilconfig present" || bad "~/.ossutilconfig missing"

say "7. ACR VPC endpoint (private pulls)"
EP=$(aliyun cr get-instance-vpc-endpoint --instance-id "$ACR_INSTANCE" --region "$REGION" 2>&1)
VPC_LINKED=$(echo "$EP" | jq -r '.LinkedVpcs[]?.VpcId' | head -1)
if [[ -n "$VPC_LINKED" ]]; then
  ok "ACR VPC endpoint on $VPC_LINKED (cluster must live in this VPC for private pulls)"
  echo "$EP" | jq -c '.LinkedVpcs[]?' >> "$ART/acr_vpc_endpoint.json"
else
  warn "no linked VPC; pulls will use the public registry address"
fi

say "8. model endpoint reachability (subagent model = main model)"
set -a; source "$ROOT/.env" 2>/dev/null; set +a
CODE=$(curl -s -o "$ART/model_probe.json" -w '%{http_code}' --max-time 60 \
  "$OPENAI_BASE_URL/chat/completions" -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"'"${MODEL_NAME:-qwen4-max}"'","messages":[{"role":"user","content":"ping"}],"max_tokens":8}')
[[ "$CODE" == "200" ]] && ok "model ${MODEL_NAME:-qwen4-max} responds via $OPENAI_BASE_URL" || bad "model endpoint HTTP $CODE"

say "9. no leftover billable resources of THIS project"
LEFT_ECS=$(aliyun ecs describe-instances --biz-region-id "$REGION" --region "$REGION" --page-size 100 2>/dev/null \
  | jq -r '[.Instances.Instance[]?|select(.InstanceName|test("^dcode-"))]|length')
LEFT_CL=$(aliyun cs describe-clusters-v1 --region "$REGION" 2>/dev/null \
  | jq -r '[.clusters[]?|select(.name|test("^dcode-"))]|length')
[[ "${LEFT_ECS:-0}" == "0" && "${LEFT_CL:-0}" == "0" ]] && ok "no dcode-* ECS/clusters running" \
  || warn "leftover dcode-* resources: ecs=$LEFT_ECS clusters=$LEFT_CL (teardown.sh will clean)"

{
  echo
  echo "## Summary"
  echo "- passed: $PASS / failed: **$FAIL** / warnings: $WARN"
  if [[ $FAIL -eq 0 ]]; then echo; echo "**STAGE0 PASSED**"; else echo; echo "**STAGE0 FAILED**"; fi
} >> "$MD"
printf '\n== summary: %s passed, %s failed, %s warnings ==\n' "$PASS" "$FAIL" "$WARN"
[[ $FAIL -eq 0 ]] || exit 1