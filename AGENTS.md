# AGENTS.md

本仓库的项目级 agent 入口。入口只用 AGENTS.md, 不建 CLAUDE.md(Claude Code 与 Codex 都读本文件)。

本仓库文档是可复刻手册: 目标不是记录变更日志, 而是让后来的 agent 按 `docs/A0.md` 到 `docs/A11.md` 的顺序重建这套 harness。阶段单篇是主路径；事件日志与投影折在 `docs/A4.md`, 多代理与任务板在 `docs/A10.md`, 通用 agent 装配与 IM/定时任务在 `docs/A11.md`。

## 项目概况

learn 是按 pi 分层自建的 agent harness 实验项目。源码分五个顶层包：`runtime` 是工程底座与通用 agent，`coding` 是编码领域工具层，`app` 是应用层与组合根；工程分层 `runtime` -> `agent` -> `ai`，`coding` 也坐在 `agent` 上，`app` 坐在四层之上：

```text
src/ai      消息、工具声明、流、事件、供应商；不依赖其它层
  message.py    四种消息与内容块
  tool.py       工具声明面与执行面
  event.py      十个事件
  stream.py     统一流契约
  providers/    供应商层: models.json 内置模型表与配置加载
src/agent   异步循环、权限与精简 Agent；只依赖 ai
  loop.py       异步循环与七个钩子
  permissions.py 权限策略
  agent.py      精简 Agent: 消息、循环、排队、中止、只读状态面; 不碰磁盘
src/runtime 工程底座: 事件日志、投影、会话、提示、压缩、扩展、技能、MCP、插件、多代理与任务板；只依赖 ai 与 agent
  runtime.py    Runtime 底座: 事件日志、投影、会话、提示、压缩、扩展、技能、持久化、子代理与任务板接线
  profile.py    AgentProfile 领域声明: 提示, 工具, 按工具审批, 技能根与扩展目录; 外部文件加载
  general.py    GeneralAgent(Runtime): 通用 agent 装配, 默认接工具/扩展/技能/压缩/子代理/任务板/定时任务/IM/权限
  entry.py      v4 事件信封与 18 种事件类型
  session.py    事件与旧条目混读、会话落盘、分支投影、崩溃恢复
  projection.py 事件到消息的纯投影: surface、压缩、请求头
  agents.py     子代理: 描述符、注册表、spawn/fork、后台管理器与投递/等待
  team.py       team 任务板: 状态机、CAS、依赖、墓碑与 team/task 事件重放
  prompt.py     八段系统提示与项目上下文
  compaction.py token 估算、切分策略与摘要
  extensions/   扩展宿主: API、注册表、钩子合成与加载
  skills/       SKILL.md 发现、frontmatter 与技能目录
    tool.py     SkillTool
  mcp/          MCP stdio 客户端与工具适配
  plugins/      工具结果裁剪
  multiagent/   subagent/send_message/list_agents/wait_agent 与 team_task 工具
  schedule/     定时任务: 持久任务库, 时间规则, 后台循环与 schedule_* 工具
  im/           IM: 持久消息库, 适配器协议, 文件适配器与 im_* 工具
src/coding 编码领域工具；只依赖 ai 与 agent
  tools/        read/write/edit/bash 与只读的 ls/grep/find、路径、截断、忽略规则、文件锁与注册表
src/app      应用层: 一次性打印模式、行式 REPL、Web 外壳、凭据、思考档位与显示; 可导入 ai/agent/runtime/coding
  main.py       print / run / serve 子命令解析与入口
  agents.py     领域 profile 发现 (内置 coding 或外部文件/.agents/agents) 与 GeneralAgent 装配
  profiles/     内置领域声明: coding.py 只声明七个编码工具
  host.py       AgentHost: 定时任务与 IM 的后台投递, 每会话串行; 由 run/serve 长驻外壳托管
  print_mode.py PrintOptions 与 run_print: 文本 stdout, 思考与工具状态 stderr
  repl.py       ReplOptions 与 run_repl: 一行一轮, 缺省每次新建时间戳会话
  skills.py     resolve_skills: None 用默认根, 空序列不用
  credentials.py refs 段读取: 值只进进程环境
  web/          路由 server、业务 handlers、SSE 接线 sse、learn/v1 formats
  static\       无依赖前端: 图片附件与页内放大、增量切块渲染、聊天区宽度拖拽、中文工具标题、会话概览（子代理/定时任务当前与共享分组/任务树整树完成）、bash 命令展开显示、顶部自动消失的临时提示 toast
```

`runtime` 是通用工程底座，不绑定任何领域：事件日志、投影、会话、提示、压缩、扩展、技能、持久化、子代理与任务板，以及 MCP、插件、多代理工具、定时任务、IM 与领域声明都在这里，`agent.Agent` 只跑循环与消息。`Runtime.run` 的入参是文本，或文本块加图片块的有序列表；图片来源（Web 上传、工具结果）由各自外壳处理，底座只认内容块。`GeneralAgent(Runtime)` 是通用 agent 产品门面：构造时自动接上领域工具与通用工具（子代理四件、任务板七件、定时任务四件、IM 四件），合并扩展与技能，从模型配置取 `context_window` 开启自动压缩，默认挂旧工具结果裁剪，按 `AgentProfile.approvals` 与外壳确认回调执行按工具审批，并登记 lead。领域 agent 只需声明 `AgentProfile`（`system`、`tools`、`approvals`、可选 `skills`/`extensions`），写成外部文件或 `cwd/.agents/agents/<名字>.py`，用 `--agent <名字或路径>` 运行；内置 `coding` profile 只是七个编码工具的声明，`coding` 包不再有产品壳。`app` 只向下依赖四个包：`print_mode.py`、`repl.py` 与 `web/` 共用 `GeneralAgent` 装配与事件分流，写与执行按 `--approval ask|allow|read-only` 决定要不要人工确认，`read-only` 不注册非只读的领域与通用工具（扩展注册的写与执行工具仍会声明，执行时被权限层拒绝）；领域声明的 `ask` 在没有确认通道的外壳直接拒绝、`deny` 永远拒绝。`run`/`serve` 在拿到真实流工厂时启动 `AgentHost`，后台投递定时任务与 IM；`print` 只提供工具；定时任务目标可用会话 id（工具在真实会话里自动绑定当前会话的 `ToolContext.session_id`，宿主按 header id 找会话文件）。Web 外壳用标准库 HTTP + 后台 asyncio，通用 SSE 在 `ai/sse.py`，`learn/v1` 在 `app/web/formats.py`；顶栏会话概览读取 `/api/overview`，展示当前 Runtime 的子代理、按当前会话/工作区共享分组的宿主定时任务与当前会话任务树，并允许人工整棵完成任务树（走 `TeamBoard.delete` 留墓碑，不给模型新增删除工具）；Web 一轮可带图，文本块在前、图片块在后，边界校验数量 4、单张 5MB、MIME 为 png/jpeg/gif/webp、base64 合法，请求体上限 32MB，模型 `input` 不含 `"image"` 时直接 400，历史回放的用户行带图；前端有附件按钮、粘贴与拖拽三个入口，气泡缩略图用页内 `dialog` 放大，流式文本按帧增量切块（`markdown.js` 的 `createBlockSplitter` 与 `createTailThrottle`）。

`tests/test_boundaries.py` 用 ast 扫描五个包，强制 `ai` 不导入 `agent`/`runtime`/`coding`/`app`、`agent` 不导入 `runtime`/`coding`/`app`、`runtime` 不导入 `coding`/`app`、`coding` 不导入 `runtime`/`app`；`app` 可导入四个下层包；没有产品门面文件级例外；跨包只用公开名。契约形状见 `docs/A0.md` 至 `docs/A11.md`；任务与进度清单见 `docs/plan.md`；未做项登记在 `docs/internals/out-of-scope.md`。

## 动手前按场景读

- 改代码、提交、开 PR → `.agents/rules/workflow.md`
- 写或改文档、做取舍 → `.agents/rules/docs.md`
- 需要本机习惯(开发流等) → `PERSONAL.md`(存在才读)
- 改契约、压缩、提示或循环的形状 → 对应的 `docs/AX.md` 阶段单篇
- 判断某能力是否在范围内 → `docs/internals/out-of-scope.md`

## 门禁命令

```powershell
uv run ruff check .          # lint
uv run ruff format --check . # 格式
uv run pyright               # 类型检查
uv run pytest               # 单测与覆盖率, 门槛 80%
just check                  # lint + typecheck + docs-check + test, 可离线跑
just web-test               # node --test tests/js/, 前端渲染行为; 没 node 时 pytest 里跳过
just web-verify <url>       # Edge headless 驱动真实页面; 对临时 serve 实例跑, 会新建/改名/删除一个临时会话
just docs-sync-check        # staged 有 src/ 改动但 docs/、README.md、AGENTS.md 都没改时失败; 豁免 LEARN_DOCS_SKIP="原因"
```

`just e2e`、`just e2e-tool`、`just e2e-write`、`just e2e-session <路径> "<问题>"`、`just print "<问题>"`、`just run` 需要真实密钥与出网，不进默认门禁。最近一次收口: 1052 passed, 覆盖率 93.59% (11785 statements, 756 miss); pyright 0; ruff 通过。真实模型与各阶段验证记录见各 `docs/AX.md` 的“验证”小节。

常用入口：`just print`、`just run`（`--continue` 续最近会话）、`just serve`（Web 外壳，缺省 `127.0.0.1:8000`）；从任意目录当通用 agent 启动用 `F:\space\learn\learn.cmd serve`（或 `learn.cmd run`），工作区就是当前目录，会话落 `<当前目录>/.learn/sessions`；`--agent <内置名|文件|目录>` 选领域声明，缺省 `coding`；定时任务与 IM 的长期投递由 `run`/`serve` 的 `AgentHost` 负责，本地文件适配器在 `<cwd>/.learn/im`，任务库在 `<cwd>/.learn/schedule.json`。learn 自己的 `AGENTS.md` 与系统提示的 docs 段只在工作区位于本仓库时出现。参数与接口见 `docs/A8.md`、`docs/A11.md` 与 `justfile`。

模型配置：包内 `src/ai/providers/models.json` 是内置表，用户级 `~/.learn/models.json` 按供应商/模型 id 覆盖（`LEARN_MODELS_FILE` 可指定其他文件）；字段与密钥引用规则见 `docs/providers.md` 与 `docs/A2.md`。

## 文档地图

- `docs/README.md`：文档地图、复刻顺序与约定
- `docs/plan.md`：任务与进度清单
- `docs/A0.md` 至 `docs/A11.md`：已完成阶段单篇
- `docs/internals/out-of-scope.md`：范围外登记
- `docs/adr/NNNN-<slug>.md`：决策记录，模板 `docs/adr/0000-template.md`
- 规矩正本：`.agents/rules/`；任务进 issue tracker，例外是 `docs/plan.md` 与阶段单篇

## 内置技能

技能在 `.agents/skills/<名字>/SKILL.md`；默认根是 `~/.agents/skills` 与 `cwd/.agents/skills`，`.learn/skills` 不再默认，只能显式 `--skills`。各技能适用场景看对应 `SKILL.md` 的 `description`。
