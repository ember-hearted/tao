# 会话存储、表面与标题

## 接入存储

`tao.runtime.store.SessionStore` 是同步协议。应用负责创建和关闭存储。每个连接只在一个执行线程中使用。SQLite 默认使用内存，传文件路径后数据会跨重启保留。PostgreSQL 需要安装 `uv sync --extra services` 并使用专用数据库或独立 schema。连接角色须有建表、索引、读写和序列使用权限。

```python
import os
from tao.runtime.store import PostgresStore, SessionStore, Store


def open_sessions() -> SessionStore:
    dsn = os.getenv("TAO_POSTGRES_DSN")
    return PostgresStore(dsn) if dsn else Store("sessions.db")
```

上例的环境变量由调用方读取。两个后端都使用 events 保存追加事件，使用 leaves 记录活动叶子。SQLite 通过写事务串行化变更，PostgreSQL 通过会话行锁保护追加及叶子更新。一次追加是原子的。跨进程部署仍需在调用层协调同一会话的多轮运行，落实租户访问校验，妥善保管包含用户内容的明文数据。同步数据库调用可能阻塞事件循环，远程连接需考虑调度与超时。定时任务、用量和 IM 的持久化独立配置。

## 事件与表面

`history(s)` 读取活动叶子向上追溯的事件链，按时间顺序返回。分支切换只更改叶子，旧事件仍可通过同会话的事件 ID 重新访问。`fork(s, target)` 将当前可见消息复制到新会话。任务板、用量和名称不随消息复制。

`surface(s)` 折叠事件，`messages(s)` 从表面提取消息。序号从 1 开始，按当前分支的事件顺序计算，包含元数据事件。执行替换时使用表面条目的 `start_seq` 和 `end_seq`，避免混用数据库行号或数组下标。

```python
from dataclasses import asdict
from tao.ai.types import Message
from tao.runtime.store import Replace, Store

store = Store()
s = "demo"
store.append(s, "message", asdict(Message(role="user", content="早期请求")))
store.append(s, "message", asdict(Message(role="assistant", content="早期答复")))
store.replace(s, Replace(1, 2), Message(role="user", content="本轮摘要"))
assert len(store.messages(s)) == 1
assert len(store.history(s)) == 3
store.close()
```

`Replace` 是闭区间。它必须完整覆盖连续的表面条目，不能跨越未投影的事件留下的空洞，也不能把工具调用和对应结果拆开。校验失败时事务回滚。替换条目保留原区间和 `source_ids`，后续仍能按原 ID 定位。压缩摘要以保留条目的 ID 为界，若边界落在合并条目或工具对内部，则回退到完整条目或工具调用的起点。

## 标题来源

`set_session_info(s, name)` 写入分支元数据，传 `None` 清除手工名称。空白名称会被拒绝。`session_info(s)` 返回 `id`、`name`、`title`、`title_source`，按下列优先级选择显示标题。

1. `manual` 使用本分支最近有效的手工名称。
2. `first_user` 使用第一条非空用户消息，合并连续空白并截取前 60 个字符。摘要和后台通知不会替代用户消息。
3. `session_id` 在无手工名称且用户消息无文本时回退到会话 ID。

## 适配器验证

`uv run pytest -q tests/test_store.py` 默认验证 SQLite。将 `TAO_TEST_POSTGRES` 指向可丢弃的测试数据库，安装 services 依赖后，用 `uv run --extra services pytest -q tests/test_store.py` 对两个后端运行同一组测试。测试会创建表和带随机会话 ID 的记录。自建存储适配器可以加入这个测试文件的 open_store 工厂。
