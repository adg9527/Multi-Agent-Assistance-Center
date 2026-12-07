# 在本地运行与复核

完整模型链路可用 `docker compose -f docker-compose.yml -f compose.models.yml up --build`。容器内必须能访问模型地址。将 DEMO_TIMEOUT 设为可覆盖判题与执行的总预算。若端点支持，可设置 MODEL_REASONING_EFFORT。应用可通过 LOG_FORMAT=json 输出结构化日志。

本机 Ollama 模型可这样接入（示例端点 19434，模型 qwen3.5:4b，容器经 host.docker.internal 访问）：

```sh
JEV_BASE_URL=http://host.docker.internal:19434/v1 JEV_MODEL=qwen3.5:4b \
FAST_MODEL_BASE_URL=http://host.docker.internal:19434/v1 FAST_MODEL_NAME=qwen3.5:4b \
SMART_MODEL_BASE_URL=http://host.docker.internal:19434/v1 SMART_MODEL_NAME=qwen3.5:4b \
JEV_TIMEOUT=400 WORKER_TIMEOUT=400 DEMO_TIMEOUT=600 MODEL_REASONING_EFFORT=none \
docker compose -f docker-compose.yml -f compose.models.yml up --build
```

demo 的 Verdict 和 Result 会带上游返回的 usage；完整记录见 [live-compose.json](../bench/results/live-compose.json)。

按 Agent / 任务查看 token 与成本：

```sh
docker compose -f docker-compose.yml -f compose.models.yml exec fast \
  python -m agent_hub.cli usage --days 7
```

台账在 `$STATE_DIR/usage.jsonl`，每行一次模型调用。`PRICE_JUDGE_INPUT`、`PRICE_FAST_INPUT`、`PRICE_SMART_INPUT` 及对应 `*_OUTPUT` 按每 100 万 token 配置；`--json` 可导出原始汇总。默认规则判题和回显 Worker 不产生 usage。

运行 `docker compose up --build -d`，随后执行 `docker compose logs demo`。成功时同一个事件会打印 Webhook、Verdict、Result 三行。再次演示用 `docker compose run --rm demo`。查看管理面用 `docker compose exec fast python -m agent_hub.cli status`。结束用 `docker compose down`。演示 RabbitMQ 使用临时内存文件系统，管理状态保存在 Compose 卷。

`http://127.0.0.1:18088/healthz` 检查入口进程。`/metrics` 提供 accepted、duplicate、unauthorized、limited 四个进程级计数。RabbitMQ 原生 Prometheus 指标在 Compose 网络的 rabbitmq:15692/metrics。生产入口需要 HTTPS 和独立凭据。标准 GitLab 请求用 X-Gitlab-Token，事件 UUID 在 TTL 内去重。可信转发器可选用 WEBHOOK_SIGNING_KEY，对 Unix 秒时间戳、英文句点和原始请求体的拼接计算 HMAC-SHA256，发送 X-Hub-Timestamp 及十六进制 X-Hub-Signature。时钟容差 300 秒。WEBHOOK_PER_MINUTE 设置单进程固定窗口总请求上限，0 关闭。多副本需要共享去重与限流状态。

**故障演练。** 在隔离栈中运行 `docker compose stop smart`，另一个终端运行 `docker compose run --rm demo`，45 秒内执行 `docker compose start smart`。检查相同事件 ID 的最终结果。测试 outbox 可运行 `python -m unittest tests.test_management.OutboxTests -v`，使用临时目录与测试发送器，不需要企业账号。

**真实模型。** 设置 JEV_BACKEND 与 WORKER_BACKEND 为 openai，为 JEV、SMART_MODEL 和 FAST_MODEL 分别配置模型名、以 /v1 结尾的基础 URL 及服务要求的 API key。运行 `python -m bench.live` 会用一条合成事件执行真实判题与分析，并拒绝规则回退。模型返回的建议供人审阅。密钥使用环境变量传入。
