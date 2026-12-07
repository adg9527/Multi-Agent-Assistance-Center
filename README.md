# Agent Hub

邮件 / GitLab 事件 → RabbitMQ → **JEV 判断** → 按复杂度路由到「聪明模型」或「轻量模型」的 agent 消费者。

## 链路

```
GitLab Webhook ─┐
                ├─▶ raw.<source>.<kind> ──▶ events.normalize
IMAP 轮询 ──────┘                              │ normalized.<source>.<kind>
                                               ▼
                                         events.dispatch   (过滤噪声)
                                               │ decision-01
                                               ▼
                                          decision.inbox    (JEV 判题)
                                               │ task.worker.<model>.<kind>
                                               ▼
                                            agent.tasks ──▶ worker.claude.inbox   (complex)
                                                        └──▶ worker.command.tasks   (simple)
```

每个环节同时投递一份到 `audit.events`，失败消息进 `agent.dead-letter`。

## 管理层（继承自大管家）

`decide` 之后除了把任务交给 worker，还长出一层「管理逻辑」，承接原 `workspace-luyh` 大管家的职责：

```
worker ──needs_human──▶ Hub ──┬─ board      任务板（tasks/open.md、board.json）
                              ├─ reports    汇报登记与决策记录
                              ├─ outbox     推送队列（先落盘，失败重试）
                              ├─ incidents  异常台账（现象/影响/修复方案）
                              └─ patrol     巡检（重发、催办、异常自查）
```

- **任务板**：一个来源一件事一张卡（Plane 编号、MR `!n`、事件 key），多个 AI 的方案挂到同一张卡上；P3 且无方案的不显示。
- **决策**：`adopt` 把选中方案记入 `decisions/adopted/`，其余自动进 `decisions/backup/` 并在卡上结案；`reject` 整案进 `decisions/rejected/`。
- **推送队列**：消息先写盘再发送，失败按 `OUTBOX_RETRY_MINUTES` 重试；`OUTBOX_MAX_ATTEMPTS=0` 表示永不放弃，超限才进 `outbox/failed/` 并升级为异常。
- **异常台账**：同一触发键去重并累计次数，告警有冷却；巡检发现恢复会自动 `resolve`。
- **状态位置**：默认 `$STATE_DIR/management/`（`MANAGEMENT_DIR` 可改）。

```bash
python -m agent_hub.cli status                     # 大盘：汇报/任务板/队列/异常
python -m agent_hub.cli board list                 # 未完成任务
python -m agent_hub.cli reports list               # 待决策清单
python -m agent_hub.cli decision adopt RPT-xxx A --note "低风险"
python -m agent_hub.cli decision reject RPT-xxx --note "不做了"
python -m agent_hub.cli outbox stats               # 推送队列
python -m agent_hub.cli outbox retry-all           # 重发死信
python -m agent_hub.cli incidents list             # 未解决异常
python -m agent_hub.cli incidents resolve INC-xxx --note "已修复"
python -m agent_hub.cli patrol                     # 手动跑一轮巡检
```

`cli all` 默认同时跑巡检线程（`--no-patrol` 关闭，`--patrol-seconds` 调间隔）。

## 快速开始

```bash
cp .env.example .env          # 填 AMQP_URL 等
pip install -r requirements.txt

python -m agent_hub.cli declare              # 幂等创建交换机/队列/绑定
python -m agent_hub.cli all                  # 单进程跑全链路（开发用）
python -m agent_hub.cli publish --source gitlab --kind merge_request \
    --title "rewrite auth middleware" --body "security + migration" --labels security
python -m agent_hub.cli peek --queue audit.events --limit 5
```

## 一键启动脚本（Windows）

| 入口 | 作用 |
| --- | --- |
| `1-start-components.cmd` | 交互式选择要启动的组件（declare / ingest / normalize / dispatch / decide / worker…），每个组件独立窗口 |
| `2-start-agents.cmd` | 交互式选择要打开的 agent 终端窗口（Claude / Codex / OpenCode / Command Code / DSH / Worker / Pipeline） |

两者都支持 `-DryRun` 只打印不启动：

```powershell
powershell -ExecutionPolicy Bypass -File launcher\start-components.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File launcher\start-agents.ps1 -DryRun
```

菜单来源：`launcher/components.json`、`launcher/agents.json`（增删条目即可扩展）。
窗口优先用 Windows Terminal（`wt`），没有则退回 `powershell -NoExit`。

## JEV 判断

`JEV_BACKEND` 可选：

- `heuristic`（别名 `mock` / `rule`）—— 零依赖的确定性规则判题，默认。
- `openai` —— 任意 `/v1/chat/completions` 且支持 `response_format=json_object` 的端点。
- `http` —— 自定义端点，POST `{model, prompt}`，返回 verdict JSON。

输出 verdict：

```json
{"complexity": "simple|complex", "model": "command|claude", "topic": "...",
 "confidence": 0.0, "priority": "low|normal|high|urgent", "reason": "..."}
```

`apply_policy`：低置信度（< `JEV_MIN_CONFIDENCE`）或 urgent 的 simple 任务会升级到 `claude`。

> 注意：`.env` 不会覆盖已存在的系统环境变量。若系统里已有 `JEV_BACKEND`，以系统值为准。

## 接入源

- **GitLab**：`ingest --what gitlab`，默认监听 `127.0.0.1:8088/webhook/gitlab`。设 `GITLAB_SECRET` 后校验 `X-Gitlab-Token`。
- **邮件**：`ingest --what email`，IMAP `UNSEEN` 轮询；事件成功入队后才标记 `\Seen`，失败留未读下次重试。
- 去重：`.state/seen-events.json` 做 TTL 去重，Webhook 重投和轮询重入不会重复入队。

## 环境变量

见 `.env.example`。关键项：`AMQP_URL`、`MQ_PREFETCH`、`JEV_BACKEND`、`JEV_MIN_CONFIDENCE`、
`GITLAB_*`、`EMAIL_*`、`WORKER_MOCK_DELAY`、`STATE_DIR`、`LOG_LEVEL`。
