# 后台宿主与 IM

一个 Host 对应一个可信工作区。传入数据库文件路径可以跨进程重启保留定时任务、IM 绑定、收发记录和重试状态。默认的 `:memory:` 仅用于临时运行。工作区隔离由调用方负责，独立租户应分开配置存储和适配器。数据库包含明文消息。

## 定时任务

任务归工作区。计划表保存规则和投递策略，创建任务时默认不读取当前会话。宿主扫描到期项，在一个事务里把消息写入持久收件箱并推进下一次触发时间。消费者再将消息交给 Agent，用户消息带有 `source="schedule"` 和稳定的 `source_id`。模型失败只改变该次执行状态，周期继续。

| target | 投递行为 |
| --- | --- |
| new（默认） | 每次投递分配新的对话，互不读取历史 |
| new_once | 第一次投递创建专属对话，后续复用 |
| this_session | 显式选择时才记录指定对话。模型只能选择发起工具调用的对话 |

```python
from tao.runtime import Host

host = Host("workspace.db")
host.schedule(title="日报", text="汇总待办", after_seconds=60, every_seconds=86400)
print(host.jobs())
host.close()
```

`GET /schedules` 返回工作区的待办计划与最近 50 条投递回执。完成的单次计划可通过回执查看执行结果。收件箱状态 pending 表示已入箱，done 和 failed 描述执行结果。取消计划不会撤回已经入箱的消息。处于同一工作区的授权用户可以看到回执内容，切勿在多租户间共用这个工作区。旧版已指定目标的计划升级时保留原投递地址。

| 工具 | 权限 | 用法 |
| --- | --- | --- |
| schedule_create | exec | 传入 title、text 和一种触发时间，可选 every_seconds 与 target |
| schedule_list | read | 返回工作区有效计划 |
| schedule_cancel | exec | 用 id 取消任务，已完成、已取消或 ID 不存在时返回 false |
| im_channels | read | 列出本会话绑定的渠道和联系人 |
| im_history | read | 读取本会话最近 20 条 IM 消息和投递状态 |
| im_send | exec | 用 channel、peer、text 对已绑定联系人排队发送，返回队列 ID |

触发时间二选一。用 `at` 指定含时区偏移的未来 ISO 时间，如 `2035-01-03T09:00:00+08:00`，或用 `after_seconds` 指定 1 至 31,536,000 秒的延迟。结果以 UTC 显示。默认只触发一次。设置 `every_seconds` 后按 60 至 31,536,000 秒的固定间隔重复，不跟随夏令时调整。停机错过多次触发后只补一次，入箱后按原计划对齐到下一次未来触发点。

## 入站与投递

以下示例在内存中模拟一个已验证来源的消息，不连接外部服务。

```python
import asyncio

from tao.runtime.host import Host


class Console:
    async def send(self, peer, text, *, idempotency_key):
        print(peer, text, idempotency_key)


async def main():
    host = Host(adapters={"demo": Console()})
    host.bind("demo", "alice", "session-1")

    async def deliver(session_id, message):
        return f"{session_id} 收到 {message.content}"

    try:
        host.receive("demo", "alice", "event-1", "你好")
        await host.tick(deliver)
        await host.tick(deliver)
    finally:
        host.close()


asyncio.run(main())
```

生产适配器在调用 `host.receive` 前必须验证平台签名、接收账号和发送者身份。部署方通过 `host.bind` 预先指定渠道与联系人的唯一目标会话，建议为每个联系人分配独立的受限会话。重复的渠道、联系人和事件 ID 在同一持久库只入队一次。调用方应在入队提交后确认平台回调。收到消息会触发一次模型运行，非空回复自动排队发回原联系人。出站适配器实现 `IMAdapter.send`，应使用 idempotency_key 防重。未配置任何适配器时无法收发 IM。

启动常驻进程时用 `asyncio.create_task(host.serve(deliver))`，关闭时取消并等待任务，再关闭 Host。没有后台进程时任务保留在库内。一次 tick 最多投递 64 个到期计划并领取一条消息，空闲时每秒检查一次。deliver 由宿主提供，应按会话互斥运行并使用该会话的权限与额度，返回最终文本，失败时抛异常。

单次执行超时 240 秒，领取租约为 300 秒，领取进程崩溃后可重新领取。IM 失败后分别延迟 2、4、8、16 秒，第五次失败标记 failed 并停止。回调成功与数据库提交之间发生崩溃仍可能重复执行，涉及外部副作用时需要业务幂等保护。投递异常日志只记录任务 ID 和异常类型。替换存储时实现 `tao.runtime.delivery.DeliveryStore` 并传给 `Host(store=...)`，保留原子领取、过期令牌隔离、入站完成和回复入队同一事务的语义。
