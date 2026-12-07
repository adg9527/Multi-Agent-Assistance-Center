# 安全说明

## 报告问题

如果发现凭据泄露、鉴权绕过、命令注入或消息重放问题，请通过 GitHub Security Advisories 私下报告，不要先开公开 issue：

<https://github.com/adg9527/Multi-Agent-Assistance-Center/security/advisories/new>

请附复现步骤、影响范围和可能的修复建议。维护者会在 7 天内确认收到。

## 部署边界

- 默认配置面向本地演示：RabbitMQ、入口和 Worker 只监听本机或 Compose 内网。
- 暴露到公网前必须启用 HTTPS、替换 `GITLAB_SECRET`、配置 `WEBHOOK_SIGNING_KEY` 与 `WEBHOOK_PER_MINUTE`，并将去重与限流状态换成共享存储。
- `.env`、`*.token`、`~/.config/workspace-wecom.json` 等包含凭据的文件不要提交；仓库只保留 `.env.example`。
- Worker 把事件标题和正文当作不可信输入发送给模型；模型输出只用于分析建议，执行前必须经过人工审批或受控执行器。

## 不在范围内

- 依赖服务（RabbitMQ、模型服务、SMTP/IMAP）本身的漏洞。
- 未按 `docs/runbook.md` 配置就直接暴露到公网造成的配置问题。
