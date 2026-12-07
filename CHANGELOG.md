# Changelog

## 未发布

新增 `bench.seed_demo`：用公开 `Hub` API 写入任务板、待决策方案、通知队列和异常台账，演示截图不再显示空大盘；补充安全说明与项目边界。

判题与 Worker 记录 OpenAI 兼容端点返回的供应商 token 用量；usage 为空时不写入输出，旧记录保持兼容。新增按 Agent 和任务的 token 台账（`STATE_DIR/usage.jsonl`）、可配置单价与 `usage` 命令，输出实际成本、fast 承接 token 和“全部走 smart”对照的估算节省。新增本地 Qwen3.5 4B 的完整 Compose 链路记录与对应评测实验。

## 1.0.0

首次提供可复现的控制面演示、配对路由评测、结构化模型 Worker、Webhook 签名与入口指标。修复独立判题命令分派及 HTTP 事件 UUID 大小写问题。运行时依赖从 uv.lock 导出并校验哈希。
