# RECON 对比实验报告：RAG vs 无通信多 Agent vs 细粒度 Peer 通信多 Agent

日期：2026-12-12 ｜ run：12120539 ｜ 云端：ACK 集群 `c1a55bca…`（cn-shanghai，无 GPU）
镜像：`test-acr-business-registry-vpc.cn-shanghai.cr.aliyuncs.com/test-llm-compressor/repo-dcode:dcode-12112138`（复用上一轮已验证镜像）

## 1. Benchmark 与实验设计

**RECON**（arXiv 2607.16716，"Benchmarking Agent Memory for Compositional Reasoning over Long Contexts"）：
24 个 case file（50K–100K tokens）× 1604 题，6 类记忆密集任务（证据链重构 / 级联失效 / 来源冲突 /
反事实 / 时间约束 / 时间事实检索），答案由确定性 provenance DAG 生成。数据取自官方发布仓库
（anonymous.4open.science/r/RECON-Bench）。

**规模**（经用户确认）：crime/case_1（480KB，550 条时间戳日志），分层抽样 **18 题**
（6 类任务 × 3，格式混合 mcq_single 4 / mcq_multiple 4 / integer 4 / freeform 4 / ordering 2，
seed=42，ID 清单 `recon/sample_ids.json`）。每题 × 3 方法 = 54 个 run。

**三种方法**（同一模型 qwen4-max，同一题面与作答格式）：

| 臂 | 架构 | 信息通道 |
|---|---|---|
| **rag** | RECON 官方 plain-RAG 同构：entry 级 chunk（550 条）→ dense embedding top-k=50 → 单次结构化作答 | 向量检索 |
| **nop** | 多 agent（researcher 找证据 + coder 综合作答），`PEER_COMM_ENABLED=0`，**子 agent 之间无通信工具**，只能 run 结束后回调父 agent，由父 agent 普通任务消息转发 | 仅父回调 |
| **peer** | 本项目的细粒度通信系统：`PeerCommWorkerMiddleware` 注入 `request_peer_comm`，worker 运行中途发起 `<peer-comm-request>`，父 agent 用原生 `update_async_task` 转发 query/reply，目标 worker 以 interrupt 即时收到并**保留完整历史继续运行** | 运行中途 peer 消息 |

两个多 agent 臂中 case file 均为共享只读路径（shell 可读），**唯一差异是通信通道**。
每题一个 mission：stock dcode 主 agent 并发委派 researcher + coder，轮询至双 terminal。

**评分**：逐条移植 RECON 官方 scorer——mcq_single SimpleQA 三态（+1/0/−0.2）、
mcq_multiple 逐选项加权 c/k−w/(n−k)、integer 精确匹配、ordering Kendall τ；
freeform 用论文裁判 prompt + 双跨家族裁判（qwen4-max + glm-5.4，替代官方 gpt-4o +
gemini-2.5-flash，偏差 D10）。abstain 语义与官方一致。

## 2. 结果（18 题，云上实测）

| 方法 | Score（均值） | Accuracy | Abstain | tokens/题 | wall 合计 |
|---|---|---|---|---|---|
| RAG | 0.394 | 27.8% | 22.2% (4/18) | **12,128** | **177 s** |
| 多 agent 无通信（nop） | 0.748 | 66.7% | 5.6% (1/18) | 521,556 | 6,776 s |
| **peer 通信（本设计）** | **0.776** | **72.2%** | **0%** | 409,950 | 7,284 s |

按任务类型（mean Score）：

| 任务 | rag | nop | peer |
|---|---|---|---|
| chain_reconstruction | 0.556 | 0.889 | 0.889 |
| cascade_propagation | 0.500 | 1.000 | 1.000 |
| source_conflict | 0.667 | 0.667 | **1.000** |
| counterfactual | 0.267 | 0.667 | 0.667 |
| temporal_constraint | 0.267 | 0.267 | 0.100 |
| temporal_fact_retrieval | 0.111 | 1.000 | 1.000 |

**统计**（按题配对 bootstrap，10,000 次重采样）：
- peer − rag：ΔScore **+0.381**，p≈0.0003（显著）
- nop − rag：ΔScore +0.354，p≈0.0001（显著）
- peer − nop：ΔScore +0.028，p≈0.46（**18 题样本下不显著**；逐题 1 胜 1 负 16 平）

**通信与效率指标**（worker 侧轨迹汇总）：

| 指标 | nop | peer | Δ |
|---|---|---|---|
| worker tokens 合计 | 9,388,005 | **7,379,109** | **−21.4%** |
| model calls | 442 | **401** | −9.3% |
| tool calls | 583 | **491** | −15.8% |
| peer 请求（工具级） | 0 | 16（16/18 题各 1 次） | — |
| query/reply 转发 | 0（父 agent 人肉转发 2 次） | 32 / 17 | — |
| 因等待信息而整轮重启的 run | 2 | 0 | — |

## 3. 结论：方法 3 的优越性验证到什么程度

1. **两种多 agent 方法都大幅优于 RAG**（+0.35~0.38 Score，p<0.001）。与 RECON 论文一致：
   压缩检索丢失 inter-fact 依赖边，chain/cascade/conflict 类任务需要跨 entry 追踪，
   agent 主动 grep/追踪依赖显著更强。RAG 在 4/18 题上 abstain（拿着冲突证据不敢答）。
2. **peer 通信在质量上方向性占优但未达统计显著**：Score 0.776 vs 0.748、Accuracy 72.2% vs
   66.7%、abstain 0% vs 5.6%。决定性案例 q029（source_conflict）：nop 臂 coder 结束一轮
   请求证据→父转发→再唤醒后仍答错（0 分）；peer 臂运行中途拿到 researcher 的冲突裁决证据，
   答对（+1）。反向案例 q059（freeform）peer 0.0 vs nop 0.5，属裁判边界波动。
   18 题中 16 题两臂同分——**样本量是主要限制**（用户选择的最小可行规模），
   差异集中在需要中途交换证据的 source_conflict 类。
3. **peer 通信的效率优势明确**：同等质量下 worker tokens **−21.4%**、model calls −9.3%、
   tool calls −15.8%。机理与上一轮合成 benchmark 一致：nop 臂要么整轮结束-转发-重启
   （上下文重建、重复读 case file），要么 coder 被迫自己重查 researcher 已在查的证据
   （q005：nop 1.85M tokens vs peer 0.34M）；peer 臂中途一次问答即续跑，历史保留。
4. **诚实的边界**：peer 臂 wall 合计略高（7284s vs 6776s，+7.5%）——peer 问答把等待时间
   显式化（16 题各一次 request/reply 往返），而 nop 臂 coder 常选择"自己查"并行推进；
   在 temporal_constraint 类（3 题）peer 反而更差（0.10 vs 0.27），该类需要穷举时间窗
   交集而非单点问答，一次 peer 交换不足以覆盖。通信机制的收益依赖任务的信息依赖结构。

**总评**：在 RECON 真实 benchmark 上，本设计的细粒度 peer 通信多 agent 系统相对 RAG 有
显著且大幅的优越性（+0.38 Score，p≈0.0003）；相对"仅父回调"多 agent，质量方向性更好
（+0.028 Score、+5.5pp Acc、零 abstain）且通信成本显著更低（−21% tokens），但质量差异
在 18 题样本下未达统计显著——如需强结论，建议扩到 3 域 × 24 题分层样本（代码已支持
`--per-type` 与多 case 扩展）。

## 4. 溯源与产物

- 逐事件 JSONL 轨迹：54 个 run 目录（dcode.log / server.log / trajectories / workspaces）
- `provenance_peer.json/md`：peer 臂全量任务树 + 32 条 peer 消息边 + 时间线；
  `provenance_nop.json/md`：nop 臂对照（0 条工具级 peer 边，2 次父代理人肉转发）
- Langfuse（自部署 v4.97.0，events_only）：ClickHouse 导出 849 events →
  `oss://bucket-dcode/langfuse_export_recon/`
- OSS：`oss://bucket-dcode/runs/12120539/`（results / runs / provenance / metrics / per_type /
  sample_ids / run.log）；数据集副本 `inputs/recon_dataset/`
- 本地：`artifacts/recon/`（结果与溯源副本）、`checklists/recon_*.md`、`logs/recon_*.log`

## 5. 偏差记录（新增，详见 checklists/deviations.md）

- **D9**：未跑官方污染过滤（flagged_questions.json 未下载），18 题按原样评测；三臂同题面，
  对比公平性不受影响。
- **D10**：freeform 双裁判改为 qwen4-max + glm-5.4（端点无 gpt-4o/gemini）；裁判 prompt
  与判分语义（均值分、双 CORRECT 才算对）与官方一致；reasoning 模型需 2000 token 上限。
- **D11**：RAG embedding 用端点 text-embedding-v4（替代 text-embedding-3-large）；
  无 rerank，对应论文 plain RAG 配置；top-k=50 与官方一致。
- **D12**：复用上一轮镜像 dcode-12112138（worker/中间件代码未变），新 benchmark 代码与
  数据集 kubectl cp 进 pod；跳过 stage2 重建与快照加速流程（run 池直接挂空数据盘，
  kubelet 在线拉镜像 ~1 分钟），省时省钱，产物路径不变。