# Tao

独立的 Python 3.12+ Agent 运行时。当前版本为 0.1.0 开发预览，面向本地单用户环境。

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
| GET /runs/{run}/events | 获取原生 SSE 事件 |
| GET /runs/{run}/events?format=ag-ui | AG-UI 的文本、工具和运行状态事件子集 |
| POST /runs/{run}/steer | 提交追加指令，当前轮结束后处理 |
| POST /runs/{run}/abort | 取消运行 |

连接关闭后运行继续。客户端可用同一格式加 Last-Event-ID 或 since 重放。每种格式保留最近 1000 帧，最多保留 32 个运行，过旧游标返回 409。事件缓冲不跨进程重启。单个访问令牌可以读取所有运行，请勿直接暴露到公网。

## 权限与预算

- 默认不加载本地工具。CLI 的 --files 允许读取当前目录，--write 额外开放写入和精确编辑，--shell 允许执行本机 Bash。写入与 Shell 逐次询问，非交互环境拒绝。Web 模式拒绝这些选项。
- 文件路径检查不提供操作系统隔离。Shell 以当前用户身份运行，可以访问工作区之外的文件。只在可信目录或隔离容器使用。MCP 服务进程同样必须可信，调用方显式指定可用工具和只读属性。
- --budget 使用 SQLite 的 local 账户累计记账，未设置时关闭。请求前预留估算输入和最大输出，成功后按上游用量结算，未报告用量与中断保留估算。估算可能偏低，真实费用可能超过预算。多 Agent 应共用同一个 Metered 实例。
- --window 启用每轮上下文检查，默认关闭。接近 80% 时尝试保留最近约 40% 的消息，按用户轮次切分。默认本地截取，--llm-summary 使用同一供应商生成摘要并计入预算。

## Python 接入

```python
import asyncio
from tao.agent.loop import Agent
from tao.app.cli import echo
from tao.runtime.store import Store


async def emit(kind, **data):
    if kind == "message_update":
        print(data["delta"], end="")


async def main():
    store = Store()
    try:
        agent = Agent(echo, store, "demo")
        await agent.run("Hello", emit)
    finally:
        store.close()


asyncio.run(main())
```

## 实现范围

| 层 | 已实现 | 待补齐 |
|---|---|---|
| A0–A2 | 数据类、七个钩子、流式循环、受限并行、两个协议 | 多模态内容块、完整事件类型和模型兼容矩阵 |
| A3–A5 | 工具校验、读写编辑、Shell、SQLite 事件与分支 | 原 v4 JSONL 迁移、断电恢复、模糊编辑与跨进程锁 |
| A6–A7 | 扩展提示段、历史压缩、旧工具结果裁剪 | 系统提示增量回放、图片卸载、精确分词 |
| A8 | CLI、REPL、Web、SSE 重放 | 完整命令面、Web 历史浏览、多用户鉴权 |
| A9 | 扩展注册、按需技能、stdio MCP 子集 | 插件发现、热加载、MCP 服务端发起的请求 |
| A10 | Python API 派生与复制会话、结构化通知、基础任务板 | 模型自主调度工具、跨进程任务竞争、完整任务状态机 |

本项目为独立重建。存储格式及 Python API 不保证与原实现直接兼容。Team 和 Board 适用于一个事件循环内的可信调用，创建子代理时应使用独立的工具与权限集合。执行中的分支不允许 fork。

## 验证

```sh
uv run ruff check
uv run ruff format --check
uv run pytest -q --cov=tao --cov-fail-under=80
uv build --wheel
```

测试使用 HTTP 模拟流和本地 stdio 测试服务，不向真实模型发送请求。
