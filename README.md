<p align="center">
  <img src="src/app/static/tau.svg" width="88" height="88" alt="τ">
</p>

# tao

通用 agent. 它在本地工作区里读文件、改文件、跑命令、搜索内容, 也可以挂技能、扩展、MCP、子代理、任务板、定时任务和即时消息. 领域差异只通过 `AgentProfile` 声明, 核心运行时不绑定某一个领域.

## 布局

```text
src/ai          消息、工具契约、流、事件、供应商. 不依赖其它包
src/agent       核心运行时. 只依赖 ai
  loop.py, agent.py, permissions.py   循环与权限, 不碰磁盘
  runtime.py    Runtime: 把循环接到会话、提示、压缩与扩展
  general.py    GeneralAgent: 装上通用工具、压缩、技能与审批
  session.py, projection.py, entry.py, prompt.py, compaction.py
  extensions/, skills/, mcp/, plugins/, multiagent/, schedule/, im/
src/workspace   工作区工具: read/write/edit/bash 与 ls/grep/find. 只依赖 ai
src/app         print、行式 REPL、Web 外壳. 依赖上面三个包
```

依赖只有向下: `agent` 与 `workspace` 都只导入 `ai`, `app` 可以导入这三者. `workspace` 不导入 `agent`. 循环三件 (`loop.py`、`agent.py`、`permissions.py`) 不导入会话、投影或 `GeneralAgent`.

## 安装

解释器与依赖由 uv 管理. 唯一运行依赖是 pillow.

```powershell
uv sync
just check     # lint + 类型检查 + 文档检查 + 测试
```

## 使用

```powershell
just run                                          # 行式 REPL, 每次新建时间戳会话
just serve                                        # Web 外壳, 缺省 127.0.0.1:8000
just print "用一句话说明你是哪个模型"             # 一次性打印
tao.cmd serve                                     # 任意目录启动, 工作区 = 当前目录
```

`--agent` 缺省是内置 profile `default`: 工作区读写、搜索与命令. 也可以传外部声明文件, 或放在 `cwd/.agents/agents/<名字>.py` 与 `~/.agents/agents/<名字>.py`.

会话写在 `<cwd>/.tao/sessions`. 定时任务库是 `<cwd>/.tao/schedule.json`, 本地 IM 在 `<cwd>/.tao/im`. 模型表的内置文件是 `src/ai/providers/models.json`, 用户覆盖在 `~/.tao/models.json` (`TAO_MODELS_FILE` 可改路径). Web 的线协议是 `tao/v1`.

`run` 与 `serve` 在拿到真实流工厂时启动后台宿主, 投递定时任务和 IM. `print` 只提供工具, 不跑这个宿主.

## 文档

- 给后来的 agent 看的入口: `AGENTS.md`
- 文档地图: `docs/README.md`
- 分层说明: `docs/A0.md` 到 `docs/A11.md`

开发用 `git switch -c <名字>`. 全部任务见 `justfile`.
