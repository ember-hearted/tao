# 能力索引

tao 现在的能力按包落位. 细节在对应阶段单篇, 这里只做索引.

| 能力 | 位置 | 说明 |
| --- | --- | --- |
| 消息、工具契约、循环事件、流 | `src/ai` | A0 |
| 供应商与模型表 | `src/ai/providers` | A2 |
| 循环、权限、规则、精简 Agent | `src/agent/loop.py`、`src/agent/rules.py` 等 | A1 |
| 会话、投影、Runtime | `src/agent/runtime.py` 等 | A4 |
| 路径上下文与只读工具 | `src/ai/path.py`、`src/workspace/tools` | A0、A3 |
| 写、改、命令、结果裁剪、可选沙箱 | `src/workspace/tools`、`src/workspace/sandbox.py` 与 `src/agent/plugins` | A5 |
| 系统提示 | `src/agent/prompt.py` | A6 |
| 压缩 | `src/agent/compaction.py` | A7 |
| print / REPL / Web | `src/app` | A8 |
| 扩展、技能、MCP | `src/agent/extensions` 等 | A9 |
| 子代理与任务板 | `src/agent/agents.py` 等 | A10 |
| GeneralAgent、定时任务、IM | `src/agent/general.py` 等 | A11 |

默认 profile 名是 `default`, 声明七个工作区工具. 其它领域用外部 `AgentProfile`, 不往核心包里加领域分支.
