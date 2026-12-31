# AGENTS.md

项目级 agent 入口. 入口只用本文件. 门禁数字只写在本文件.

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
- `print`、`repl`、`web` 共用 `src/app/agents.py`. `--approval` 主选项为 `read-only`、`workspace-write`、`bypass`、`auto-review`. 默认 `workspace-write`. 显式 `--approval` 锁定, 否则会话继承工作区, 工作区继承全局. 兼容 `ask`、`allow`; 旧值 `full-access`、`danger-full-access` 并入 `bypass`
- `read-only` 只留 `category == "read"`. 点名 `deny` 始终拒绝. `auto-review` 只用真实用户原文授权, AI 按低/中/高风险判定, 仅高危询问用户, 拒绝或异常直接拒绝, 无通道则拒绝. 模型和思考档位从下一请求生效，不改变已发出的请求和工具批
- 工具只执行动作. `agent.rules` 按会话 `PathContext.root` 判断边界. `workspace-write` 工作区内完全放行, 工作区外读取允许, 非读取操作直接拒绝. 沙箱独立且默认关闭, `--sandbox` 或设置 `sandbox` 打开. 设置 `auto_review` 控制审批选择器是否显示 `auto-review`, 默认隐藏
- 自动审批与扩展的 `complete` 共用 `src/agent/decision.py` 的单轮判定管道: 不带工具, 30 秒超时, 尊重中止, 只接受正常收尾且无工具调用的答复; 策略、允许组合与失败兜底留在各自调用方
- 用户可改设置以 `src/app/settings.py` 的 `UI_SETTINGS` 为清单. Web 设置页与 TUI `/settings` 按 `surfaces` 同步接入, `tests/test_settings_parity.py` 检查两边都接上
- PR 模式只在主分支可用, 开关存 `tao.pr`, 工具 `pr_list`、`pr_merge`、`pr_cleanup` 只在开启时出现; 列表用 Markdown 无序列表, 合并或整理后必须用 `ask_user` 询问是否归档开发对话和清理 Worktree
- 扩展按内置、命令行、profile、`~/.tao/extensions`、`<cwd>/.tao/extensions` 收集, 同一解析路径只留第一次
- `tao` 和 `tui` 在启动目录独立运行，按目录隔离会话，不监听端口。`attach` 和 `acp` 接入已有本机服务，`web` 是 `serve` 的别名。每个工作区共享一个前台会话。切换不会中止后台会话，每个运行中的会话独立维护审批和事件。
- TUI 的 `Editor` 保留各会话的输入与历史，审批和提问单独输入。`Transcript` 按消息列表与布局缓存历史行。扩展命令和快捷动作沿用服务端注册表，TUI 将动作返回的消息放入草稿。
- `run`、`tui` 与 `serve` 有流工厂时调用 `AgentHost.start`. `print` 构造宿主但不启动. `GET /api/overview` 刷新工作区名、用量和会话概览
- 一轮最多 4 张图, 单张 5MB, png、jpeg、gif、webp, 请求体 32MB. 常量 `MAX_IMAGES`、`MAX_REQUEST_BYTES` 在 `src/app/web/server.py`
- 技能文件 `.agents/skills/<名字>/SKILL.md`. 默认根 `~/.agents/skills` 与 `cwd/.agents/skills` (`src/agent/skills/catalog.py` 的 `default_skill_roots`)
- `.tao/skills` 不是默认根, 用 `--skills`. 工作区在本仓库时, `src/agent/prompt.py` 才读本文件并附 docs 段
- 会话工作目录属于会话, 不绑进程 cwd. 相对路径从该会话的根解析
- 会话按工作区存放 `~/.tao/sessions/workspaces/<目录标识>/`. `tui`、`run`、`print`、`serve` 主工作区与 Web 添加的工作区按工作目录解析同一目录, 不跟进程启动目录走. 旧版平铺在根目录的 jsonl 会话启动时按能判断出的归属搬进工作区目录. 任务 `<cwd>/.tao/schedule.json`. IM `<cwd>/.tao/im`
- 重新编辑或重发用户消息走 `/api/chat` 的 `edit_entry_id`: 只追加 `context/edit`, 原位改该条内容并删掉它之后的旧消息, 下一轮从这条消息重新开始. 旧行留在日志里, 不改写. TUI 双 Esc 与 `/rewind` 共用回退, 走 `/api/client` 的 `rewind`, 同样只追加 `context/edit` 删除目标用户消息及之后旧消息, 原提问回填输入框
- 模型表默认空. 内置 `src/ai/providers/models.json`, 用户覆盖 `~/.tao/models.json` (`TAO_MODELS_FILE`); 供应商 `disabled: true` 隐藏内置条目
- bash 注入 `TAO_SESSION_ID`、`TAO_SESSION_PROVIDER`、`TAO_SESSION_MODEL`、`TAO_WORKSPACE`、`TAO_TEMP_DIR`。运行时子进程统一由 `ai.process.spawn` 启动。Windows 管道子进程用 `CREATE_NO_WINDOW`; Bash 保留控制台继承并用 `SW_HIDE` 隐藏新窗口, 不显式创建控制台。`allow` 下普通命令自动执行, 点名 `.tao`、`/proc/`、凭据或密钥变量时仍要确认; `bypass` 跳过确认与这类拦截

## 场景

| 改什么 | 文档 |
| --- | --- |
| 模型配置字段 | `docs/providers.md` |
| 写或改扩展 | `docs/extensions.md` |
| 部署、存储、中继、MCP | `docs/deployment.md` |
| 提问与单次审批 | `docs/internals/ask-user.md` |
| 是否在范围内 | `docs/internals/out-of-scope.md` |
| 本机开发流 | `PERSONAL.md` (没有就跳过) |

## 门禁

提 PR 时按阶段检查，不要把下面的命令全部串行跑一遍。

1. 开发时只跑相关测试，如 `uv run pytest --no-cov tests/test_docs.py`。局部测试不代表全量覆盖率达标。
2. 改了前端，推送前另跑 `just web-test`，pre-push 不含这项。
3. 推送用 `just push` 或 `just push-ci`。`just push` 走本地门禁：已安装 pre-push 时由 hook 跑 `uv run pyright` 和全量并行 `uv run pytest -q -n auto`，未安装时先跑 `just check` 并复核自动修复。`just push-ci` 跳过本地 pre-push 钩子直接推，全量门禁交给 GitHub Actions 在 PR 和 `main` 上运行，适合本地只跑了相关测试后使用。两者都会为长检查期间的 SSH 连接保活，避免连接被远端断开。
4. 后台执行推送，命令超时至少设为 600 秒。用原任务 ID 查询结果，仍在运行时不要重推。连接中断后先核对远端分支与本地提交再重推，不手敲 `--no-verify` 绕过钩子（要走 CI 门禁就用 `just push-ci`）。

- `just check` = lint + typecheck + `scripts/check_docs.py` + `scripts/check_comments.py` + pytest. lint 会 `ruff check --fix` 并 `ruff format` (改文件). 只检查用 `uv run ruff check .` 和 `uv run ruff format --check .`
- `just web-test` = `node --test tests/js/*.js`. pytest 门槛 80%, `pyproject.toml` 的 `--cov-fail-under=80`
- 不进默认门禁: `just e2e`、`just e2e-tool`、`just e2e-write`、`just e2e-session`、`just print`、`just run`. 需要真实密钥与出网
- `scripts/check_docs.py` 检查本地链接, 拒绝写死通过数和覆盖率, 只允许白名单内的 `.md`, 且 `README.md` <= 150 行、`AGENTS.md` <= 100 行
- `scripts/check_comments.py` 扫描 `src/` 的 `.py`/`.js`/`.css`: 禁止装饰分隔注释, 非空行不少于 30 的文件纯注释密度不超过 20%
- 仓库内 `uv run`、`just` 只使用仓库 `.venv`. 不执行 `uv tool install --editable` 或改动用户的全局 `tao`; 验证源码版 Web 用 `uv run tao web --port 8001`, 不占用全局服务默认的 8000
- GitHub Actions (`.github/workflows/ci.yml`) 在 push 到 `main` 与 pull request 时自动跑 lint、format、pyright、docs、comments、pytest 和 `just web-test` 的等价命令

当前门禁: 1821 passed, 8 skipped, 覆盖率 91.14% (22472 statements, 1990 miss). pyright 无错误. ruff 通过.

## 文档地图

- `docs/README.md`: 索引
- `docs/providers.md`: 模型配置
- `docs/deployment.md`: 部署、存储、中继、MCP
- `docs/extensions.md`: 扩展开发
- `docs/internals/ask-user.md`: 提问与单次审批
- `docs/internals/out-of-scope.md`: 范围外
