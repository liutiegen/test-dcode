# 细粒度 Peer 通信 Multi-Agent 系统 — 实验报告

日期：2026-12-12 ｜ 代码：github.com/liutiegen/test-dcode (main, commit 5d5dbcd)
镜像：`test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com/test-llm-compressor/repo-dcode:dcode-12112138`
（digest `9fd9f6cae779…`）｜ 运行：ACK 集群 `c5a1e821…`（cn-shanghai，无 GPU）

## 1. 系统概述

基于 langchain / langgraph / langgraph-api / deepagents 实现：

- **主 agent**：原生 dcode（deepagents-code 0.2.19，headless `-n … -S all -q`），通过
  `[async_subagents.*]` 委派 coder / researcher 两个远程子 agent（langgraph dev 服务）。
- **细粒度 peer 通信**：`PeerCommWorkerMiddleware`（worker.py）给 worker 注入
  `request_peer_comm` 工具。worker 运行中途即可发起 `<peer-comm-request>`，中间件经
  `_ParentNotifierMiddleware` 把 `[COORDINATION REQUEST …]` 块注入主 agent 的任务通知；
  主 agent 用 `update_async_task` 原样转发 `<peer-comm-query>` / `<peer-comm-reply>`，
  目标 worker 以 interrupt 方式即时收到并恢复运行——**无需等对方任务结束**。
  baseline 臂关闭该工具（PEER_COMM_ENABLED=0），信息只能靠主 agent 普通任务消息人肉转发。
- **完整溯源**：`TrajectoryLogMiddleware`（trajectory.py）逐事件写 JSONL
  （run_start / model_response / tool_call / run_end，含 thread/parent/task id）；
  `provenance.py` 重建整棵任务树、peer 消息边与时间线，输出 JSON + Markdown。
- **可观测性**：`TracingMiddleware`（observability.py）经 LangChain callback 把
  worker 的模型/工具 span 上报自部署 Langfuse（同节点 docker compose，v4.97.0）。
- 每个 worker 有独立 workspace（LocalShellBackend, virtual_mode）；文件工具强制相对路径
  （见 deviations D7）。

单元/集成校验：`tests_peer_comm.py` **58 项全过**（离线）。

## 2. Benchmark 设计

3 个跨依赖任务（benchmark/tasks.py）：researcher 独占权威 spec 卡，coder 必须拿到其中的
精确参数才能实现并通过**确定性验收**（file_contains / answer_contains / exec_python，
无 LLM 评审）。每任务跑两臂（peer / baseline），共 6 个 mission；每臂重启独立
langgraph dev 服务，主 agent 轮询直至两任务 terminal。

## 3. 结果（云上实测，run 12112146）

| task | arm | exit | wall(s) | checks | peer 请求 | runs c/r | model calls c/r | tokens c/r |
|---|---|---|---|---|---|---|---|---|
| T1_rate_limiter | peer | 0 | 131.1 | 5/5 | 1 | 2/2 | 6/4 | 38709/21728 |
| T1_rate_limiter | baseline | 0 | 152.7 | 5/5 | 0 | 2/2 | 6/4 | 34528/20004 |
| T2_wire_format | peer | 0 | 129.1 | 3/3 | 1 | 2/2 | 5/4 | 30760/22211 |
| T2_wire_format | baseline | 0 | 149.1 | 3/3 | 0 | 2/2 | 6/6 | 33244/32581 |
| T3_retry_policy | peer | 0 | 174.8 | 3/3 | 1 | 2/2 | 6/4 | 43337/29953 |
| T3_retry_policy | baseline | 0 | 187.7 | 3/3 | 0 | 2/2 | 7/4 | 44315/26350 |

汇总（worker 侧，3 任务合计）：

| 指标 | peer | baseline | Δ |
|---|---|---|---|
| 验收 checks | 11/11 | 11/11 | 持平（全部通过） |
| wall 合计 | **435.0 s** | 489.5 s | **-11.1%** |
| tokens 合计 | **186,698** | 191,022 | -2.3% |
| model calls | **29** | 33 | -12.1% |
| tool calls | **22** | 24 | -8.3% |
| peer 请求/任务 | 1 | 0（协调者转发） | — |

**结论**：两臂都能完成任务，但 peer 臂在全部 3 个任务上更快（单任务 -7% ~ -14%），
模型调用更少——细粒度通信让 coder 在运行中途拿到 spec 即继续实现，而 baseline 需要
coder 先结束一轮"我需要 X"、协调者转发、再唤醒，多一轮完整的 run/上下文重建。
每个 peer 任务恰好 1 次 `peer-comm-request`，query/answer 双向各 1 次，符合设计。

smoke mission（researcher 执行 `uname -a`、coder peer 询问内核名并写 kernel.txt 验证）
先行通过：`SMOKE MISSION COMPLETE — researcher: success; coder: success`。

## 4. 溯源与轨迹

- `provenance.json/md`（run 12112146）：12 threads、15 条 peer 消息边、156 条时间线事件，
  覆盖全部 6 个 mission 的父子委派与转发链。
- Langfuse：自部署 v4.97.0 为 events_only 模式（REST traces API 404，见 D6），
  轨迹直接导出 ClickHouse `default.events_core/events_full`：95 events（含全部
  benchmark + smoke 的 ChatOpenAI span），已存 OSS `langfuse_export/`。
- JSONL 原始轨迹（12 个文件）随 run 目录存 OSS。

## 5. 产物位置（oss://bucket-dcode）

- `runs/12112146/benchmark_results.json`、`runs/12112146/benchmark_runs/<task_arm>/`
  （dcode.log / server.log / trajectories / workspaces）
- `runs/12112146/provenance.json`、`provenance.md`
- `langfuse_export/events_core.jsonl`、`events_full.jsonl(.gz)`
- `inputs/cpython-3.14.9-x86_64-linux.tar.gz`（构建输入）
- 本地：`checklists/`（各 stage 清单 + deviations D1–D8）、`logs/`、`artifacts/`

## 6. 偏差摘要（详见 checklists/deviations.md）

D1 ACR GitHub OAuth 失效 → kaniko 云上构建（同一目标 repo）；D5 依赖版本钉死；
D6 Langfuse v4 events_only → ClickHouse 导出；D7 workspace 路径嵌套 bug 已修
（dcode-12112138 起）；D8 跳过 run 池重建（保留在线环境，滚动更新镜像）。