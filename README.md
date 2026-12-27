# Durable Tool Agent

**工单已经创建，Agent 在保存回执前崩溃了。重启后该不该再调一次工具？**

这个单机实验把 Agent 的任务队列和工单服务放在两个独立的 SQLite 文件中。两个数据库之间没有共享事务。模型可以拟定一张工单，执行权由审批状态、领取租约和尝试次数共同决定。

[执行器与工单服务](workflow.py) · [本地与模型规划器](planner.py) · [故障注入测试](tests/test_recovery.py) · [恢复记录](examples/recovery.json)

## 先复现一次丢失回执

Python 3.9+，只用标准库。演示在临时目录中创建虚构的工单，使用可控时钟，不会真的等待 30 秒。

```bash
python agent.py demo
python -m unittest discover -s tests -v
```

| 模拟时间 | 队列记录 | 工单服务 |
| --- | --- | --- |
| 第 100 秒 | 审批后领取，写入方在返回前超时 | 创建 T-0001 |
| 第 130 秒 | 原租约到期，旧执行者不能再提交回执 | 仍为 1 张 |
| 第 131 秒 | 新执行者沿用同一操作 ID，再次调用并保存回执 | 返回原来的 T-0001 |

最终 **2 次尝试、1 张工单**。另一项测试会启动独立 Python 进程，提交工单后用 `os._exit(23)` 立即退出。父进程从磁盘接管任务，再核对工单数量和回执。

## 审批和恢复怎么配合

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> rejected: 拒绝
    pending --> ready: 批准固定参数
    ready --> running: 领取并生成租约
    running --> running: 租约过期且还有预算
    running --> done: 有效持有者提交回执
    running --> review: 再次领取时预算耗尽
    review --> done: 查到相同操作和参数的回执
    running --> done: 租约过期后查到回执
```

- **执行权**。领取使用短事务，调用工具时不持有队列锁。每次领取生成新的持有者令牌。旧持有者即使稍后返回，也无法覆盖新结果。
- **业务幂等**。同一任务始终沿用同一个操作 ID。工单服务用唯一约束去重，若同一 ID 的参数不同就拒绝处理。
- **只读核对**。`reconcile` 在工单库中查找已有记录，不发起新建操作。写回时还要核对尝试序号。如果查询期间已有新执行者接管，过期查询结果被丢弃。
- **预算**。默认最多领取 3 次。用尽预算且租约到期后，再次领取会转为人工复核。查不到工单时保持待查状态。

## 手动走一遍

```bash
python agent.py submit "紧急：登录故障"
```

检查返回的工单计划，把其中的 `id` 填到下面的变量里。命令使用同一工作目录下的 `state/`。要拒绝任务就把 `approve` 换成 `reject`。

```bash
JOB="替换成上一步的任务ID"
python agent.py show "$JOB"
python agent.py approve "$JOB"
python agent.py work "$JOB"
python agent.py show "$JOB"
```

如果执行中断，租约到期后先运行 `python agent.py reconcile "$JOB"`。只有在确认业务端支持操作 ID 去重的情况下，才适合重试未知结果的写操作。

## 可选的模型规划

默认按关键词进行本地分流。显式使用 `submit "问题" --model` 时，需要环境变量 `AGENT_CHAT_URL`（完整的 HTTPS Chat Completions 地址）、`AGENT_MODEL` 和 `AGENT_API_KEY`。这会把输入交给配置的模型服务，可能产生费用。模型只能给出标题、分组和优先级，额外的审批字段会导致计划被拒绝。测试使用模拟响应，未测试真实外部服务。

## 哪些保证有边界？

八个线程同时领取时只有一个获准执行。但租约本身不能阻止外部写入，去重依赖工单服务长期保存操作 ID 和回执。两次独立提交的任务有不同 ID。这里没有跨主机时钟协调、审批用户鉴权或后台轮询，CLI 模拟的是单机工作流。不要直接接入真实支付、退款或其他不可逆工具。
