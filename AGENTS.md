# AGENTS.md

本仓库的项目级 agent 入口. 入口只用 AGENTS.md.

tao 是通用 agent. 源码四个顶层包: `ai` 是契约, `agent` 是核心运行时, `workspace` 是工作区工具, `app` 是外壳.

```text
src/ai      消息、工具声明、流、事件、供应商; 不依赖其它包
  message.py    四种消息与内容块
  tool.py       工具声明面与执行面
  event.py      十个循环事件
  stream.py     统一流契约
  providers/    models.json 内置模型表与配置加载
src/agent   核心运行时; 只依赖 ai
  loop.py       异步循环与钩子
  jobs.py       工具执行期限、后台任务与结果通知
  permissions.py 权限策略
  agent.py      精简 Agent: 消息、循环、排队、中止; 不碰磁盘
  runtime.py    Runtime: 事件日志、投影、会话、提示、压缩、扩展、技能
  general.py    GeneralAgent(Runtime): 通用工具、压缩、子代理、任务板、定时任务、IM、权限
  profile.py    AgentProfile 与外部声明加载
  entry.py      会话事件信封与条目种类
  session.py    会话落盘、分支投影、崩溃恢复
  projection.py 事件到消息的投影
  prompt.py     系统提示与项目上下文
  compaction.py token 估算、切分与摘要
  agents.py     子代理描述符、注册表、spawn/fork
  team.py       任务板
  extensions/   扩展宿主
  skills/       SKILL.md 发现与技能工具
  mcp/          MCP stdio、HTTP、SSE 和 WebSocket 客户端
  plugins/      旧工具结果裁剪
  multiagent/   子代理与任务板工具
  schedule/     定时任务
  im/           即时消息
src/workspace 工作区工具; 只依赖 ai
  tools/        read/write/edit/bash 与 ls/grep/find
src/app      应用层; 可导入 ai、agent、workspace
  main.py       print / run / serve
  agents.py     profile 发现与 GeneralAgent 装配
  profiles/     内置 default: 七个工作区工具
  host.py       run/serve 的定时任务与 IM 宿主
  print_mode.py 一次性打印
  repl.py       行式 REPL
  web/          HTTP、SSE、tao/v1
  static/       无构建步骤的前端
```

`agent.Agent` 只跑循环与消息. `Runtime` 把循环接到磁盘. `GeneralAgent` 在构造时接上领域工具和通用工具 (子代理、任务板、定时任务、IM), 合并扩展与技能, 按模型 `context_window` 开启自动压缩, 并按 `AgentProfile.approvals` 做按工具审批. 领域 agent 只声明 `AgentProfile` (`system`、`tools`、`approvals`, 可选 `skills`/`extensions`), 写成外部文件或 `cwd/.agents/agents/<名字>.py`, 用 `--agent` 运行. 内置名是 `default`.

`app` 的 `print`、`repl` 与 `web` 共用这套装配. `--approval ask|allow|read-only` 决定写与执行要不要确认. `read-only` 不注册非只读的领域与通用工具. `ask` 在没有确认通道的外壳里直接拒绝, `deny` 永远拒绝. `run`/`serve` 在拿到真实流工厂时启动 `AgentHost`; `print` 不启动. Web 顶栏读 `/api/overview`. 一轮可带图: 最多 4 张, 单张 5MB, MIME 为 png/jpeg/gif/webp, 请求体上限 32MB.

`tests/test_boundaries.py` 用 ast 扫描四个包: `ai` 不导入其它包, `agent` 不导入 `workspace`/`app`, `workspace` 不导入 `agent`/`app`, 循环三件不导入会话模块. 跨包只用公开名.

## 动手前按场景读

- 改契约、循环、会话、提示、压缩、外壳、扩展或多代理 → 对应的 `docs/A0.md` 至 `docs/A11.md`
- 写或改扩展插件 → `docs/extensions.md`
- 判断某能力是否在范围内 → `docs/internals/out-of-scope.md`
- 模型配置字段 → `docs/providers.md`
- 需要本机习惯(开发流等) → `PERSONAL.md`(存在才读)

## 门禁命令

```powershell
uv run ruff check .          # lint
uv run ruff format --check . # 格式
uv run pyright               # 类型检查
uv run pytest                # 单测与覆盖率, 门槛 80%
just check                   # lint + typecheck + docs-check + test
just web-test                # node --test tests/js/
just docs-sync-check         # staged 有 src/ 改动但文档没改时失败; 豁免 TAO_DOCS_SKIP="原因"
```

`just e2e`、`just e2e-tool`、`just e2e-write`、`just e2e-session`、`just print`、`just run` 需要真实密钥与出网, 不进默认门禁.

最近一次收口: 1114 passed, 覆盖率 92.63% (13725 statements, 1012 miss); pyright 0; ruff 通过.

常用入口: `just print`、`just run` (`--continue` 续最近会话)、`just serve` (缺省 `127.0.0.1:8000`). 安装为全局命令 (`uv tool install --python 3.14 --editable ".[server]"`) 后, 从任意目录启动用 `tao serve` 或 `tao run`, 工作区是当前目录, 会话默认落 `~/.tao/sessions`; 未安装时仓库内可用 `tao.cmd`. `--agent` 缺省 `default`. 定时任务与 IM 由 `run`/`serve` 的 `AgentHost` 投递. 本地文件适配器在 `<cwd>/.tao/im`, 任务库在 `<cwd>/.tao/schedule.json`. tao 自己的 `AGENTS.md` 与系统提示的 docs 段只在工作区位于本仓库时出现.

模型配置: 包内 `src/ai/providers/models.json` 是内置表, 用户级 `~/.tao/models.json` 按供应商/模型 id 覆盖 (`TAO_MODELS_FILE` 可指定其他文件). 子进程里的会话环境变量是 `TAO_SESSION_ID`、`TAO_SESSION_PROVIDER`、`TAO_SESSION_MODEL`、`TAO_WORKSPACE`.

## 文档地图

- `docs/README.md`: 文档地图
- `docs/A0.md` 至 `docs/A11.md`: 分层说明
- `docs/adr/0000-template.md`: 决策记录模板
- `docs/plan.md`: 能力索引
- `docs/internals/out-of-scope.md`: 范围外
- `docs/providers.md`: 模型配置
- `docs/extensions.md`: 扩展开发手册

## 内置技能

技能在 `.agents/skills/<名字>/SKILL.md`. 默认根是 `~/.agents/skills` 与 `cwd/.agents/skills`. `.tao/skills` 不是默认根, 只能显式 `--skills`.
