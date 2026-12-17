# Tao

独立的 Python 3.12+ Agent 运行时。面向可信工作区，提供 GeneralAgent 通用门面和可单独使用的 Runtime。

## 快速体验

安装 uv 后，在仓库根目录运行以下命令。echo 模式只回显输入，用于离线检查流式链路。

```sh
uv sync --locked
uv run tao --provider echo "你好，Tao"
uv run tao --provider echo --session demo
```

接入真实模型时，将 TAO_MODEL 和 TAO_KEY 设为模型名与密钥。可用 TAO_URL 指定包含版本前缀的受信任 API 基址。默认使用 OpenAI Chat Completions，也可用 --provider anthropic 选择 Messages。不要将密钥提交到 Git。更换供应商前检查 TAO_URL 是否仍指向旧地址。

```sh
uv run tao --session notes --window 32000 --budget 100000 "请解释事件溯源"
uv run tao --provider anthropic --session notes
```

省略提问进入 REPL，输入 /exit 退出。相同数据库下的同名会话复用上下文，默认数据库为 .tao/events.db。会话和工具结果保存为明文，避免在不受信任的目录运行。临时对话可加 --db :memory: 。

## 压缩与超级管理

在 Web 或终端单独输入 `/compact`，压缩当前会话的旧上下文，保留最近一轮和完整历史。返回压缩前后的估算 token 数。历史较短或摘要没有节省空间时跳过。默认在本地截取旧消息，启动时可加 `--llm-summary` 生成语义摘要。

Web 输入框左上角的「超级管理」开关对当前主会话生效。使用支持工具调用的模型，按需批准分派。主代理只获得分派工具，同名子代理在后续阶段沿用原会话。点击顶部进度卡查看子会话，点击「主会话」返回。运行中可旁观其他会话，空闲时可直接追问或单独压缩子会话。两边的草稿互相独立。

终端可以用 `uv run tao --supervisor --session review --files` 启动，进度输出到标准错误。默认每次派单都需要批准，显式指定 `--approval read-only` 时不能派单。echo 模型只回显消息，不会派单。

## 本地 Web 与流式接口

```sh
export TAO_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run tao --serve --provider echo
```

打开 http://127.0.0.1:8787/ ，在本地令牌框填入 TAO_TOKEN 的值。浏览器页面不持久化令牌。页面每次刷新创建新会话，API 客户端可以复用会话 ID。

下列接口均要求 Authorization Bearer 令牌。

| 请求 | 功能 |
|---|---|
| POST /sessions/{session}/runs | 提交 `{"text":"hello"}` 并获取 run ID，同会话运行中返回 409 |
| POST /sessions/{session}/compact | 压缩当前会话，返回 changed、before、after |
| GET /sessions/{session}/overview | 获取原始对话、任务和子代理进度 |
| GET /runs/{run}/events | 获取原生 SSE 事件 |
| GET /runs/{run}/events?format=ag-ui | AG-UI 的文本、工具和运行状态事件子集 |
| POST /runs/{run}/steer | 提交追加指令，当前轮结束后处理 |
| POST /runs/{run}/abort | 取消运行 |

连接关闭后运行继续。客户端可用同一格式加 Last-Event-ID 或 since 重放。每种格式保留最近 1000 帧，最多保留 32 个运行，过旧游标返回 409。内存缓冲不跨进程重启。选用 Redis 时可在保留期内跨进程重放。单个访问令牌可以读取所有运行，请勿直接暴露到公网。

## 权限与预算

- 默认不加载本地工具。CLI 的 --files 允许读取当前目录，--write 额外开放写入和精确编辑，--shell 允许执行本机 Bash。默认写入与 Shell 逐次询问，非交互环境拒绝。Web 模式拒绝这些选项。
- 文件路径检查不提供操作系统隔离。Shell 以当前用户身份运行，可以访问工作区之外的文件。只在可信目录或隔离容器使用。MCP 服务进程同样必须可信，调用方显式指定可用工具和只读属性。
- --budget 使用 SQLite 的 local 账户累计记账，未设置时关闭。请求前预留估算输入和最大输出，成功后按上游用量结算，未报告用量与中断保留估算。估算可能偏低，真实费用可能超过预算。多 Agent 应共用同一个 Metered 实例。
- --window 指定每轮上下文上限，未指定时使用模型配置。接近 80% 时尝试保留最近约 40% 的消息，按用户轮次切分。默认本地截取，--llm-summary 使用同一供应商生成摘要并计入预算。

## Python 接入

```python
import asyncio
from tao import GeneralAgent
from tao.app.cli import echo
from tao.runtime.store import Store


async def emit(kind, **data):
    if kind == "message_update":
        print(data["delta"], end="")


async def main():
    store = Store()
    try:
        agent = GeneralAgent(echo, store, "demo")
        await agent.run("Hello", emit)
    finally:
        store.close()


asyncio.run(main())
```

## 扩展与部署

- [通用门面、领域配置、审批和模型](docs/general.md)
- [会话存储、Replace 和标题](docs/storage.md)
- [独立定时消息、后台投递与 IM](docs/host.md)

`--serve --host --team` 启用后台投递与任务板。可通过 `--approval read-only|ask|allow` 选择策略。定时任务由工作区统一管理，默认每次投递到独立对话。

安装 `uv sync --locked --extra services` 后，可用 `TAO_POSTGRES_DSN` 配置会话存储，用 `TAO_REDIS_URL` 和 `TAO_REDIS_NAMESPACE` 配置 SSE 中继。运行时也需使用 `uv run --extra services tao`。未设置时使用 SQLite 和内存。更换会话存储不会迁移旧数据，预算、定时消息和 IM 默认仍保存在本地 SQLite。

单个服务进程拥有运行、取消、审批与会话互斥。跨实例部署时应让操作回到运行所在的进程。Redis 只提供事件重放，默认保留一小时。应用需自行提供租户身份、访问控制和独立的存储命名空间。

## 验证

```sh
uv run ruff check
uv run ruff format --check
uv run pytest -q --cov=tao --cov-fail-under=80
uv build --wheel
```

测试使用 HTTP 模拟流和本地 stdio 测试服务，不向真实模型发送请求。
