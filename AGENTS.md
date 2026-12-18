# AGENTS.md

本仓库的项目级 agent 入口. 入口只用本文件.

tao 是通用 agent. 四个顶层包: `ai` 是契约, `agent` 是核心运行时, `workspace` 是工作区工具, `app` 是外壳.

## 包边界

依赖只向下.

- `ai` 不导入 `agent`、`workspace`、`app`
- `agent` 只导入 `ai`
- `workspace` 只导入 `ai`
- `app` 可导入 `ai`、`agent`、`workspace`
- 跨包只用公开名. 不导入下划线开头的模块或符号

`tests/test_boundaries.py` 用 ast 扫描 `src` 下四个包的全部 `.py`. 循环三件是 `src/agent/loop.py`、`src/agent/agent.py`、`src/agent/permissions.py`. 这三份文件只做循环与权限. 它们不导入会话、投影或 `GeneralAgent`.

```text
src/ai
  message.py      四种消息: system, user, assistant, toolResult
  tool.py         工具声明面与执行面
  event.py        十个循环事件
  stream.py       统一流契约
  providers/      models.json 与配置加载
src/agent
  loop.py         异步循环与钩子
  jobs.py         工具执行期限、后台任务与结果通知
  permissions.py  权限策略
  agent.py        精简 Agent: 消息、循环、排队、中止. 不碰磁盘
  runtime.py      事件日志、投影、会话、提示、压缩、扩展、技能
  general.py      GeneralAgent
  profile.py      AgentProfile 与外部声明加载
  entry.py        会话事件信封与条目种类
  session.py      会话落盘、分支投影、崩溃恢复
  projection.py   事件到消息的投影
  prompt.py       系统提示与项目上下文
  compaction.py   token 估算、切分与摘要
  agents.py       子代理描述符、注册表、spawn/fork
  team.py         任务板
  extensions/     扩展宿主
  skills/         SKILL.md 发现与技能工具
  mcp/            MCP 客户端: stdio、HTTP、SSE、WebSocket
  plugins/        旧工具结果裁剪
  multiagent/     子代理与任务板工具
  schedule/       定时任务
  im/             即时消息
src/workspace
  tools/          read、write、edit、bash、ls、grep、find
src/app
  main.py         print / run / serve
  agents.py       profile 发现与 GeneralAgent 装配
  profiles/       内置 default: 七个工作区工具
  host.py         run/serve 的定时任务与 IM 宿主
  print_mode.py   一次性打印
  repl.py         行式 REPL
  web/            HTTP、SSE、tao/v1
  static/         无构建步骤的前端
```

## 装配

`agent.Agent` 只跑循环与消息. `Runtime` 把循环接到磁盘. `GeneralAgent` 在构造时接上领域工具和通用工具, 合并扩展与技能, 在模型 `context_window` 有值时按阈值自动压缩, 并按 `AgentProfile.approvals` 做按工具审批.

领域 agent 只声明 `AgentProfile`. 业务面是 `system`、`tools`、`approvals`. `skills`、`extensions`、`subagents`、`team`、`schedule`、`im`、`mcp`、`jobs` 可选. 外部文件提供 `build_profile()` 或 `profile = AgentProfile(...)`. 目录入口按 `agent.py`、`profile.py` 查找. 名字也可放在 `cwd/.agents/agents/<名字>.py` 与 `~/.agents/agents/<名字>.py`. `--agent` 缺省 `default`, 定义在 `src/app/profiles/default.py`.

`print`、`repl` 与 `web` 共用 `src/app/agents.py`. `--approval` 是 `ask`、`allow` 或 `read-only`. `read-only` 只保留 `category == "read"` 的工具. 按工具名 `deny` 直接拒绝. `ask` 在没有确认通道时拒绝. `run` 与 `serve` 在有流工厂时调用 `AgentHost.start`. `print` 构造宿主但不启动. 网页用 `GET /api/overview` 刷新工作区名、用量和会话概览.

一轮最多 4 张图. 单张 5MB. MIME 为 png、jpeg、gif、webp. 请求体上限 32MB. 常量是 `src/app/web/server.py` 的 `MAX_IMAGES` 与 `MAX_REQUEST_BYTES`.

## 动手前按场景读

改对应层时同步该层文档. 不把变更日志写进阶段单篇.

- 消息、工具契约、流、循环事件: `docs/A0.md`
- 异步循环、权限、精简 Agent: `docs/A1.md`
- 模型供应商: `docs/A2.md`
- 工作区只读工具: `docs/A3.md`
- 会话、投影、Runtime: `docs/A4.md`
- 写工具、命令、上下文裁剪: `docs/A5.md`
- 系统提示: `docs/A6.md`
- 上下文压缩: `docs/A7.md`
- 应用外壳: `docs/A8.md`
- 扩展、技能、MCP: `docs/A9.md`
- 子代理与任务板: `docs/A10.md`
- 通用装配、定时任务、IM: `docs/A11.md`
- 写或改扩展: `docs/extensions.md`
- 判断某能力是否在范围内: `docs/internals/out-of-scope.md`
- 模型配置字段: `docs/providers.md`
- 提问与单次审批: `docs/internals/ask-user.md`
- 部署、存储、中继、MCP: `docs/deployment.md`
- 本机开发流: `PERSONAL.md`. 文件不存在就跳过

索引在 `docs/README.md`.

## 门禁命令

```powershell
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest
just check
node --test tests/js/*.js
just web-test
just docs-sync-check
```

`just check` 等于 lint、typecheck、`scripts/check_docs.py`、pytest. 其中 lint 会执行 `ruff check --fix` 和 `ruff format`, 会改文件. 只检查时用上面的 `ruff check .` 与 `ruff format --check .`. `just web-test` 就是 `node --test tests/js/*.js`.

pytest 覆盖率门槛是 80%, 写在 `pyproject.toml` 的 `--cov-fail-under=80`.

`just docs-sync-check` 在 staged 含 `src/` 改动, 且 `docs/`、`README.md`、`AGENTS.md` 都没改时失败. 豁免环境变量是 `TAO_DOCS_SKIP`, 原因至少 5 个字符. 它不进 `just check`.

`just e2e`、`just e2e-tool`、`just e2e-write`、`just e2e-session`、`just print`、`just run` 需要真实密钥与出网. 不进默认门禁.

当前门禁: 1164 passed, 5 skipped, 覆盖率 92.68% (14255 statements, 1043 miss). pyright 无错误. ruff 通过.

门禁数字只写在本文件. `scripts/check_docs.py` 拒绝 `README.md`、`docs/README.md`、`docs/plan.md`、`docs/providers.md` 里的 `\d+ passed` 和 `覆盖率 \d+%`.

## 约定

全局命令: `uv tool install --python 3.14 --editable ".[server]"`. 之后 `tao serve` 与 `tao run` 的工作区是当前目录. 未安装时用 `tao.cmd`. `just serve` 缺省 `127.0.0.1:8000`.

会话默认 `~/.tao/sessions`. 定时任务是 `<cwd>/.tao/schedule.json`. 本地 IM 是 `<cwd>/.tao/im`. 内置模型表是 `src/ai/providers/models.json`. 用户覆盖是 `~/.tao/models.json`, 路径可用 `TAO_MODELS_FILE`. bash 子进程注入 `TAO_SESSION_ID`、`TAO_SESSION_PROVIDER`、`TAO_SESSION_MODEL`、`TAO_WORKSPACE`.

工作区在本仓库内时, 系统提示才带 docs 段, 并读取 `AGENTS.md` 作为项目上下文. 逻辑在 `src/agent/prompt.py`.

技能文件是 `.agents/skills/<名字>/SKILL.md`. 默认根是 `~/.agents/skills` 与 `cwd/.agents/skills`, 见 `src/agent/skills/catalog.py` 的 `default_skill_roots`. `.tao/skills` 不是默认根. 需要时用 `--skills` 显式指定.

提交信息遵循 Conventional Commits. 模板是 `.gitmessage`. PR 正文用 `.github/pull_request_template.md`.

## 文档地图

- `docs/README.md`: 文档地图
- `docs/A0.md` 至 `docs/A11.md`: 分层说明
- `docs/adr/0000-template.md`: 决策记录模板
- `docs/plan.md`: 能力索引
- `docs/internals/out-of-scope.md`: 范围外
- `docs/internals/ask-user.md`: 提问与单次审批
- `docs/providers.md`: 模型配置
- `docs/extensions.md`: 扩展开发手册
- `docs/deployment.md`: 部署、存储、中继与 MCP
