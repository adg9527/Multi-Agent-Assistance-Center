# Agent Hub · 研发事件的 Agent 编排与运维控制面

[![CI](https://github.com/adg9527/Multi-Agent-Assistance-Center/actions/workflows/ci.yml/badge.svg)](https://github.com/adg9527/Multi-Agent-Assistance-Center/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)

把 GitLab 和邮件事件送到合适的模型，并把需要人工判断的结果交给任务板。每次分流保留理由，通知失败可以追踪和重试。

要解决的问题：研发事件来自多个入口，不同任务该用好模型还是轻量模型没有统一判断；调用失败、重复投递和需要人拍板的结论，通常散落在聊天窗口里，事后无法追溯。Agent Hub 把「判题 → 分流 → 执行 → 人工接管 → 通知重试」做成一条可观测、可回放的链路，本身不训练模型。

Agent Hub routes engineering events through RabbitMQ to tiered model workers. The local demo exposes the routing decision and worker result for one synthetic issue.

```mermaid
flowchart LR
  G[GitLab webhook] --> Q[RabbitMQ]
  E[IMAP 邮件] --> Q
  Q --> N[标准化与过滤] --> J[JEV 事件复杂度判定器]
  J --> F[轻量 Worker]
  J --> S[复杂 Worker]
  F --> R[结果事件]
  S --> R
  R --> H[需要人工处理时登记任务]
  H --> B[决策归档与通知重试]
```

## 运行演示

安装 Docker Compose，在仓库根目录执行。首次运行需要拉取镜像和依赖。

```sh
docker compose up --build -d
docker compose logs -f demo
```

demo 自动发送合成 GitLab issue，等待同一事件的判题和执行结果后退出。默认使用规则判题和回显 Worker，整个演示无需 API key。重放用 `docker compose run --rm demo`。下图按实际运行输出逐步回放。[运行记录](docs/assets/terminal.txt)

![Webhook、判题、Worker、任务板与管理大盘回放](docs/assets/demo.gif)

默认 demo 只验证链路，管理大盘是空的。用同一套 `Hub` API 写入示例任务、方案、异常和推送记录，再看管理面：

```sh
docker compose exec fast python -m bench.seed_demo --reset
docker compose exec fast python -m agent_hub.cli status
docker compose exec fast python -m agent_hub.cli board list
docker compose exec fast python -m agent_hub.cli incidents list
```

## 实测结果

| 条件 | 本次结果 | 复核 |
|---|---|---|
| 发布确认前注入失败，模拟接入进程重启并重送同一事件 | 每例恰好成功发布一次的用例从 0/20 提升到 20/20 | [基线](bench/results/publish-retry-before.json) · [修改后](bench/results/publish-retry-after.json) |
| 24 个合成路由样例，8 个留出 | 留出集全送复杂档命中 4/8，启用策略后 7/8。开发集 15/16 | [原始逐例结果](bench/results/routing.json) |
| 留出集规则判题与策略，本地 40 次计时 | 中位数 15.7 µs，P95 26.8 µs | [评测口径](docs/evaluation.md) |
| Compose 中串行发送 20 条 webhook，确认对应结果 | 20/20 完成，P95 368.42 ms，1.92 条/秒。首次请求 5.73 秒，计入总耗时 | [原始延迟](bench/results/pipeline.json) |
| 暂停复杂 Worker，入队后启动 | [单次恢复演练记录](bench/results/recovery.json) | [复现步骤](docs/runbook.md) |
| 完整 Compose 栈（RabbitMQ → 判题 → Worker），本地 Qwen3.5 4B | 安全审查事件判为 complex → claude：判题 18.934 秒、188 tokens；Worker 7.955 秒、144 tokens，`needs_human=true` 转入任务板 | [原始 verdict 与 Worker 输出](bench/results/live-compose.json) |

`python -m bench.routing` 重跑路由实验，`docker compose exec fast python -m bench.pipeline` 重跑端到端测量。端到端样本使用默认 0.2 秒模拟处理延时，串行速率描述此工作负载。人工节时、真实任务验收、跨 Agent 接管、记忆和 RAG 的指标定义见[评测设计](docs/evaluation.md)。

## 管理面与可靠性

消息发布确认、消费 ACK、重投和死信队列覆盖不同故障阶段。管理层把同一来源的任务聚合到一张卡，记录采纳与驳回，保存失败通知和重发状态。事件去重采用有期限的本地记录。部署边界和故障窗口见[设计说明](docs/design.md)。

```sh
docker compose exec fast python -m agent_hub.cli status
docker compose exec fast python -m agent_hub.cli board list
docker compose exec fast python -m agent_hub.cli incidents list
docker compose exec fast python -m agent_hub.cli usage
```

![管理大盘：3 张任务卡、3 份待决策方案、2 条待发通知、1 起未解决异常](docs/assets/status.png)

## 开发与模型接入

两次真实模型运行都使用本地 Qwen3.5 4B。直接调用一次：README 拼写问题，CPU 冷启动 174.594 秒，判为 simple → command；首次 180 秒超时的尝试走了规则回退，未计入成功样本，该记录没有 usage 字段。完整 Compose 栈一次：安全审查事件，判题 18.934 秒判为 complex → claude，Worker 7.955 秒并标记需要人工处理；判题 188 tokens、Worker 144 tokens，合计 332 tokens，已写入原始记录。这里验证的是判题和分析接口，实际代码修改仍需其他执行器。[直接调用记录](bench/results/live.json) · [Compose 链路记录](bench/results/live-compose.json)

判题与 Worker 的输出带上游返回的 `usage`（prompt/completion/total）；每次调用按 `task_id` 追加到 `$STATE_DIR/usage.jsonl`，汇总方式见下节。

支持 Python 3.11 及以上。`uv sync --frozen` 安装锁定环境；也可用 `python -m pip install --require-hashes -r requirements.txt`。测试用 `python -m unittest discover`。CI 检查 Ruff、mypy、pytest、覆盖率及 Compose 冒烟。

设置 `JEV_BACKEND=openai` 与 `WORKER_BACKEND=openai` 可使用兼容 Chat Completions 的模型进行判题和分析。Worker 发送来源、类型、标题与正文，返回摘要、建议动作及人工介入标志。真实模型实验入口是 `python -m bench.live`。[配置与实验步骤](docs/runbook.md) · [配置示例](.env.example)

## Token 与成本

每次模型调用都会把供应商返回的 `usage` 按 `task_id` 追加到 `$STATE_DIR/usage.jsonl`：判题记为 `judge`，轻量 Worker 记为 `fast`，复杂 Worker 记为 `smart`。配置每 100 万 token 的输入/输出价格后，可以同时看到 token 和成本：

```sh
docker compose -f docker-compose.yml -f compose.models.yml exec fast \
  python -m agent_hub.cli usage --days 7
```

输出包括每个 Agent 的调用次数、输入/输出/合计 token 和实际成本，每个任务的 judge/fast/smart token、实际成本，以及“按相同 token 数全部走 smart”的对照成本与估算节省。`--json` 输出机器可读结果；`--days` 限制时间窗口。默认 echo + 规则判题没有模型 usage，只有启用模型后端并实际调用后才有记录。

示例输出（token 来自一条 simple 和一条 complex 的真实模型调用；单价为示例值，不是供应商报价）：[原始汇总](bench/results/usage-two-tasks.json)

```text
agent   calls    prompt  completion     total  cost
judge      2       299          73       372  0.000059
fast       1        89          44       133  0.000013
smart      1        90          59       149  0.000133
合计         4       478         176       654  0.000206
模型: judge=qwen3.5:4b ｜ fast=qwen3.5:4b ｜ smart=qwen3.5:4b

- d8be7fdfc97f…  Fix README typo
  judge 184 · fast 133 · 合计 317 · 成本 0.000042 · 全 smart 0.000139 · 省 0.000097
- e7e7fef2cfb8…  Review a security change
  judge 188 · smart 149 · 合计 337 · 成本 0.000164 · 全 smart 0.000164 · 省 0.000000

实际成本 0.000206 USD · 轻量档承接 133 tokens · 全 smart 估算 0.000303 USD · 估算节省 0.000097 USD（32.1%）
```

`PRICE_JUDGE_INPUT`、`PRICE_FAST_INPUT`、`PRICE_SMART_INPUT` 及对应的 `*_OUTPUT` 按每 100 万 token 配置，`PRICE_CURRENCY` 仅用于显示。估算节省假设轻量档的 token 数在复杂档下不变；轻量档承接的 token 数会单独列出，实际节省取决于模型用量和定价。

## 项目边界

- Worker 当前做判题与影响分析，不直接修改代码；真正的执行器（Agent CLI、CI Job）需要另行接入，审批门禁接在提交/推送之前。
- 路由评测是 24 条合成英文 issue、8 条留出；样本量小，token 成本下降比例取决于实际模型定价和流量结构，不把档位变化直接等同为金额收益。
- 管理状态默认落在单机磁盘，多副本部署需要共享去重、限流和任务板存储；故障窗口见[设计说明](docs/design.md)。

| 路径 | 内容 |
|---|---|
| agent_hub/sources、stages | 事件接入、过滤、判题与 Worker |
| agent_hub/management | 任务板、决策、通知、异常和巡检 |
| launcher | Windows 组件与 Agent 终端启动器 |
| bench | 评测输入、实验代码、原始结果与 `seed_demo` 演示数据 |
| docs | [运行手册](docs/runbook.md)、[架构](docs/design.md)、[路由决策记录](docs/adr/0001-routing-baseline.md) |

[版本记录](CHANGELOG.md) · [安全说明](SECURITY.md) · [MIT 许可证](LICENSE)
