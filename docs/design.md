# 事件与人工决策

GitLab 通过 HTTP 推送，邮件通过 IMAP 轮询。去重键、消息 ID 和任务 ID 分别对应来源、队列投递和执行实例。RabbitMQ 负责缓冲及重投，管理层使用本地磁盘保存决策和投递记录。演示为每个消费者启动独立进程。

```mermaid
stateDiagram-v2
    [*] --> Received
    Received --> Routed: 标准化与判题
    Routed --> Completed: Worker 返回摘要
    Routed --> AwaitingReview: 需要人工处理
    AwaitingReview --> Adopted: 采纳方案
    AwaitingReview --> Rejected: 驳回方案
    Adopted --> Archived
    Rejected --> Archived
```

Publisher 使用 broker confirm。消费者成功处理后 ACK，解码失败进入死信路径。处理函数抛错时请求重投，最终行为由队列类型和投递次数配置决定。写盘、调用外部服务和 ACK 之间存在崩溃窗口，生产指标应分别统计重复投递与重复副作用。Worker 当前会记录管理层交接异常后继续发布完成事件，人工卡片落盘成功率需要单独核验。

发送通知时 outbox 先写待发记录，失败保留尝试次数和下次执行时间，达到上限后由巡检升级异常。同一触发键合并异常记录，巡检负责心跳和恢复检查。详见 [运行手册](runbook.md)。
