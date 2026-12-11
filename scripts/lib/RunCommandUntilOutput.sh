#!/usr/bin/env bash
set -uo pipefail

# 解析 --key value 参数
declare -A parsed=()
raw_args=("$@")
i=0
while [[ $i -lt ${#raw_args[@]} ]]; do
    arg="${raw_args[$i]}"
    if [[ "$arg" =~ ^--(.+)$ ]]; then
        key="${BASH_REMATCH[1]}"
        ((i++))
        if [[ $i -lt ${#raw_args[@]} ]]; then
            parsed["$key"]="${raw_args[$i]}"
        else
            parsed["$key"]=""
        fi
    fi
    ((i++))
done

pre_command="${parsed[pre-command]-}"
pre_script="${parsed[pre-script]-}"
repeat_command="${parsed[repeat-command]-}"
repeat_script="${parsed[repeat-script]-}"
condition_code="${parsed[condition]-}"
post_command="${parsed[post-command]-}"
post_script="${parsed[post-script]-}"
poll_interval="${parsed[poll-interval]:-2.0}"
max_time="${parsed[max-time]:-300.0}"

if [[ -z "$condition_code" ]]; then
    echo "ERROR: 必须指定 --condition" >&2
    exit 1
fi
if [[ -z "$repeat_command" && -z "$repeat_script" ]]; then
    echo "ERROR: 必须指定 --repeat-command 或者 --repeat-script" >&2
    exit 1
fi

start_at=$(date +%s.%N)
lastOutput=""

if [[ -n "$pre_script" ]]; then
    echo "VERBOSE: 执行 pre-script" >&2
    eval -- "$pre_script"
fi
if [[ -n "$pre_command" ]]; then
    echo "VERBOSE: 执行 pre-command: $pre_command" >&2
    eval -- "$pre_command" >/dev/null
fi

while true; do
    if [[ -n "$repeat_script" ]]; then
        echo "VERBOSE: 执行 repeat-script" >&2
        lastOutput=$(eval -- "$repeat_script" 2>&1)
    else
        echo "VERBOSE: 执行 repeat-command: $repeat_command" >&2
        lastOutput=$(eval -- "$repeat_command" 2>&1)
    fi

    set +e
    eval -- "$condition_code"
    cond_rc=$?
    set -u

    if [[ $cond_rc -eq 0 ]]; then
        echo "VERBOSE: 条件满足，准备执行后置逻辑" >&2
        if [[ -n "$post_script" ]]; then
            eval -- "$post_script"
        fi
        if [[ -n "$post_command" ]]; then
            eval -- "$post_command" >/dev/null
        fi
        echo "$lastOutput"
        exit 0
    fi

    now=$(date +%s.%N)
    elapsed=$(echo "$now - $start_at" | bc -l)
    if (( $(echo "$elapsed >= $max_time" | bc -l) )); then
        echo "ERROR: 轮询超时（max-time=$max_time s），已退出。最后一次输出：" >&2
        echo "$lastOutput" >&2
        exit 2
    fi

    sleep "$poll_interval"
done