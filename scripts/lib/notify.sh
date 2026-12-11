#!/usr/bin/env bash
# notify_user_via_dingtalk  (strategy.notify_user)
#
# 用途：工作流需要中断、或出现异常时给用户发 DingTalk 消息。
#
# 关于占位符：WEBHOOK_BASE / SECRET 里保留的是用户提供的占位符（用户明确
# 说明是故给的）。因此这个脚本按「尽力而为」工作：
#   * 未配置真实 token 时，只写本地日志并返回 0，绝不因为通知失败而阻塞工作流
#     （通知是旁路，不是前置条件）；
#   * 配置了真实 token 时，按 DingTalk 加签规则发送。
# 这样既满足「中断时通过 notify_user 策略发消息」的契约，又不会让一个
# 永远发不出去的 webhook 把整个 stage 卡死。
set -uo pipefail

WEBHOOK_BASE="${DINGTALK_WEBHOOK_BASE:-https://oapi.dingtalk.com/robot/send?access_token=xxx}"
SECRET="${DINGTALK_SECRET:-替换你的secret}"
MSG="${1:-}"
LOG_DIR="${LOG_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/logs}"
mkdir -p "$LOG_DIR" 2>/dev/null || true

if [[ -z "$MSG" ]]; then
  echo "usage: $0 <message>" >&2
  exit 2
fi

# Always leave an audit trail, whether or not the webhook works.
printf '[%s] NOTIFY %s\n' "$(date -u +%FT%TZ)" "$MSG" >> "$LOG_DIR/notify.log"

if [[ "$WEBHOOK_BASE" == *"access_token=xxx"* || "$SECRET" == "替换你的secret" ]]; then
  # Placeholder still in place: recorded, not sent. Not an error.
  printf '[%s] (placeholder webhook, message not sent)\n' "$(date -u +%FT%TZ)" >> "$LOG_DIR/notify.log"
  exit 0
fi

TS=$(date +%s%3N)
SIGN=$(printf "%s\n%s" "$TS" "$SECRET" | openssl dgst -sha256 -hmac "$SECRET" -binary | base64)
WEBHOOK="${WEBHOOK_BASE}&timestamp=${TS}&sign=${SIGN}"

BODY=$(jq -cn --arg m "$MSG" '{msgtype:"text", text:{content:$m}}')
CODE=$(curl -s -o /tmp/dingtalk_resp.$$ -w '%{http_code}' -X POST "$WEBHOOK" \
         -H 'Content-Type: application/json' -d "$BODY" 2>/dev/null || echo 000)
RESP=$(cat /tmp/dingtalk_resp.$$ 2>/dev/null || true)
rm -f /tmp/dingtalk_resp.$$
printf '[%s] http=%s resp=%s\n' "$(date -u +%FT%TZ)" "$CODE" "${RESP:0:200}" >> "$LOG_DIR/notify.log"
# Notification failure must never abort the caller.
exit 0