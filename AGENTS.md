# AGENTS.md

项目级 agent 入口. 入口只用本文件. 改对应层时同步该文档, 不把变更日志写进阶段单篇. 门禁数字只写在本文件.

## 依赖

| 包 | 可导入 |
| --- | --- |
| `ai` | 不导入 `agent`、`workspace`、`app` |
| `agent` | `ai` |
| `workspace` | `ai` |
| `app` | `ai`、`agent`、`workspace` |

- 跨包只用公开名. 不导入 `_` 开头的模块或符号
- `tests/test_boundaries.py` 用 ast 扫描 `src` 下四个包的全部 `.py`
- `src/agent/loop.py`、`src/agent/agent.py`、`src/agent/permissions.py` 不导入会话、投影或 `GeneralAgent`

## 不变量

- `Agent` 只跑消息与循环, 不碰磁盘. `Runtime` 把循环接到磁盘
- `GeneralAgent` 构造时接领域工具和通用工具, 合并扩展与技能. `context_window` 有值时按阈值自动压缩. `/compact` 手动压缩不受阈值限制. 按 `AgentProfile.approvals` 审批
- 领域 agent 只声明 `AgentProfile`. 业务面是 `system`、`tools`、`approvals`. 可选 `skills`、`extensions`、`subagents`、`team`、`schedule`、`im`、`mcp`、`jobs`、`context_mode`、`window_size`
- 外部文件提供 `build_profile()` 或 `profile = AgentProfile(...)`. 目录入口按 `agent.py`、`profile.py` 查找
- 内置 `default` 在 `src/app/profiles/default.py`. 也可放 `cwd/.agents/agents/<名字>.py` 与 `~/.agents/agents/<名字>.py`
- `print`、`repl`、`web` 共用 `src/app/agents.py`. `--approval` 为 `ask`、`allow`、`bypass`、`read-only`
- `read-only` 只留 `category == "read"`. 按工具名 `deny` 直接拒绝. `ask` 无确认通道则拒绝. `allow` 自动执行普通命令, 点名受保护配置或密钥的 bash 仍要确认. `bypass` 完全放开, 不询问也不拦截这类命令
- 工具只执行动作. 读工具不挂路径规则, 相对路径相对会话 `PathContext.root` 解析, 绝对路径与根外路径可读. 写路径边界在 `agent.rules`, 不写进工具. 可选沙箱默认关闭, `--sandbox` 或设置 `sandbox` 打开
- 用户可改设置以 `src/app/settings.py` 的 `UI_SETTINGS` 为清单. Web 设置页与 TUI `/settings` 按 `surfaces` 同步接入, `tests/test_settings_parity.py` 检查两边都接上
- 扩展按命令行、profile、`~/.tao/extensions`、`<cwd>/.tao/extensions` 收集, 同一解析路径只留第一次
- `tao`、`tui`、`attach` 和 `acp` 接入已有本机服务，`web` 是 `serve` 的别名。每个工作区共享一个前台会话。切换不会中止后台会话，每个运行中的会话独立维护审批和事件。见 `docs/A8.md`
- TUI 的 `Editor` 保留各会话的输入与历史，审批和提问单独输入。`Transcript` 按消息列表与布局缓存历史行。扩展命令和快捷动作沿用服务端注册表，TUI 将动作返回的消息放入草稿。
- `run` 与 `serve` 有流工厂时调用 `AgentHost.start`. `print` 构造宿主但不启动. `GET /api/overview` 刷新工作区名、用量和会话概览
- 一轮最多 4 张图, 单张 5MB, png、jpeg、gif、webp, 请求体 32MB. 常量 `MAX_IMAGES`、`MAX_REQUEST_BYTES` 在 `src/app/web/server.py`
- 技能文件 `.agents/skills/<名字>/SKILL.md`. 默认根 `~/.agents/skills` 与 `cwd/.agents/skills` (`src/agent/skills/catalog.py` 的 `default_skill_roots`)
- `.tao/skills` 不是默认根, 用 `--skills`. 工作区在本仓库时, `src/agent/prompt.py` 才读本文件并附 docs 段
- 会话工作目录属于会话, 不绑进程 cwd. 相对路径从该会话的根解析
- 会话 `~/.tao/sessions`. 任务 `<cwd>/.tao/schedule.json`. IM `<cwd>/.tao/im`
- 模型 `src/ai/providers/models.json`. 覆盖 `~/.tao/models.json` (`TAO_MODELS_FILE`)
- bash 注入 `TAO_SESSION_ID`、`TAO_SESSION_PROVIDER`、`TAO_SESSION_MODEL`、`TAO_WORKSPACE`、`TAO_TEMP_DIR`。运行时子进程统一由 `ai.process.spawn` 启动。Windows 管道子进程用 `CREATE_NO_WINDOW`; Bash 继承或分配隐藏控制台, 避免 Git Bash 拉起的原生程序另开窗口。`allow` 下普通命令自动执行, 点名 `.tao`、`/proc/`、凭据或密钥变量时仍要确认; `bypass` 跳过确认与这类拦截

## 场景

| 改什么 | 文档 |
| --- | --- |
| 消息、工具契约、流、循环事件 | `docs/A0.md` |
| 异步循环、权限、精简 Agent | `docs/A1.md` |
| 模型供应商 | `docs/A2.md` |
| 工作区只读工具 | `docs/A3.md` |
| 会话、投影、Runtime | `docs/A4.md` |
| 写工具、命令、上下文裁剪 | `docs/A5.md` |
| 系统提示 | `docs/A6.md` |
| 上下文压缩 | `docs/A7.md` |
| 应用外壳 | `docs/A8.md` |
| 扩展、技能、MCP | `docs/A9.md` |
| 子代理与任务板 | `docs/A10.md` |
| 通用装配、定时任务、IM | `docs/A11.md` |
| 写或改扩展 | `docs/extensions.md` |
| 是否在范围内 | `docs/internals/out-of-scope.md` |
| 模型配置字段 | `docs/providers.md` |
| 提问与单次审批 | `docs/internals/ask-user.md` |
| 部署、存储、中继、MCP | `docs/deployment.md` |
| 本机开发流 | `PERSONAL.md` (没有就跳过) |

## 门禁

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

- `just check` = lint + typecheck + `scripts/check_docs.py` + pytest. lint 会 `ruff check --fix` 并 `ruff format` (改文件). 只检查用上面两条 ruff
- `just web-test` = `node --test tests/js/*.js`. pytest 门槛 80%, `pyproject.toml` 的 `--cov-fail-under=80`
- `just docs-sync-check`: staged 含 `src/` 且 `docs/`、`README.md`、`AGENTS.md` 都没改则失败. `TAO_DOCS_SKIP` 至少 5 个字符. 不进 `just check`
- 不进默认门禁: `just e2e`、`just e2e-tool`、`just e2e-write`、`just e2e-session`、`just print`、`just run`. 需要真实密钥与出网
- `scripts/check_docs.py` 拒绝 `README.md`、`docs/README.md`、`docs/plan.md`、`docs/providers.md` 里的 `\d+ passed` 和 `覆盖率 \d+%`

当前门禁: 1336 passed, 7 skipped, 覆盖率 91.94% (17152 statements, 1382 miss). pyright 无错误. ruff 通过.

## 文档地图

- `docs/README.md`: 索引
- `docs/adr/0000-template.md`: 决策记录模板
- `docs/plan.md`: 能力索引
- 分层单篇与手册: 见上表
