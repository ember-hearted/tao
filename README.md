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
uv tool install --python 3.14 --editable ".[server]"   # 安装 tao 命令到 ~/.local/bin, 任意目录可启动
just check     # lint + 类型检查 + 文档检查 + 测试
```

`uv tool install --editable` 会让全局 `tao` 命令直接使用当前仓库代码，工作区默认是启动时的当前目录；环境变量和模型配置仍从 `~/.tao`、`~/.dsh` 等用户目录读取。`uv tool install` 会把可执行文件放到 `~/.local/bin`（`uv tool update-shell` 可确保该目录在 PATH 中）。

手动克隆仓库或换机器时，再执行一次初始化：

```powershell
git config commit.template .gitmessage
pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

### 规范

- 提交信息遵循 Conventional Commits（commit-msg hook 强制，手写时 `git commit` 会带出模板提示）
- commit message 内容完整性（commit-msg hook 强制）：`fix` 必填 现象/成因/复测，`perf` 必填 基线/优化/度量，`refactor` 必填 动机/验证，详见 `.gitmessage`
- PR body 按 `.github/pull_request_template.md` 填写：说明动机、改动范围、取舍、影响与验证结果，删除空章节（开 PR 时 GitHub 自动带出）
- commit 阶段：lint + format + 密钥扫描（秒级）；push 阶段：类型检查 + 单测
- 开发流走分支模式：新功能用 `just branch <名字>`（或 `git switch -c <名字>`）在主工作区开分支，完成后推送分支、开 PR 合并；不使用 worktree，偏好正本见 `PERSONAL.md`

## 使用

```powershell
just run                                          # 行式 REPL, 每次新建时间戳会话
just serve                                        # Web 外壳, 缺省 127.0.0.1:8000
just print "用一句话说明你是哪个模型"             # 一次性打印
tao serve                                         # 任意目录启动, 工作区 = 当前目录
tao run                                           # 任意目录启动 REPL
tao print "你好"                                  # 任意目录一次性打印
```

未安装全局 `tao` 命令时，仓库内仍可用 `tao.cmd` 作为 Windows 兜底入口。

默认 `ask` 模式下，需要审批的工具会在内置网页输入区上方显示参数。点「仅本次允许」才执行，点「拒绝」不会修改审批设置。终端输入 `y` 允许，回车拒绝。普通 [ask_user 提问](docs/internals/ask-user.md) 可以回答或跳过，不会授权工具。

本机运行 `tao serve` 后，点击侧栏「新对话」上方的目录名，输入另一个可信目录的绝对路径，选择「添加并打开」。点「新标签页 ↗」可以同时查看两个工作区。各工作区在同一端口独立运行，切换目录不会停止原任务。重启后，点击「重新打开」恢复附加工作区。

输入框下方可查看会话性能与 token 用量。点击数字查看模型和工具耗时、平均首个输出耗时、输入输出与缓存明细。「设置 → 常规 → 性能与用量」可切换简洁和详细显示。回复中的中间说明随思考与工具步骤折叠，正文保留最终答复。

Web 侧栏的会话操作对有内容的会话只做归档，不删除记录。空会话是临时草稿：不能归档，切换会话时会自动关闭。切到「已归档」可以搜索、只读预览或恢复会话。`--continue` 只续接未归档的会话。

想先看计划，可以发送 `/plan 给报表增加 CSV 导出，先支持当前筛选条件`。本轮可以查询资料、保存计划和提问，不执行命令、改项目文件或派单。点击输入框上方的计划进度查看目标、下一步和每项的验收标准。用「调整计划」补充要求，确认后点「按计划执行」。两个按钮都会先填入草稿，发送后才生效。计划随会话保存。

在 Web 输入框上方点击或滑动「超管模式」。主代理对齐需求、按可验收的成果派单并汇总结果；子代理结果异步回传，不会卡住主代理的轮次。在右上角会话概览里查看子代理与执行记录，还可把面板钉住保持可见。开关按会话保存，子代理不会额外获得写文件或执行命令的权限。见 [子代理与任务板](docs/A10.md)。

同一槽位的「人话模式」只改变主代理对用户的回复：少术语、短句、先给结论，讲结构或流程时配一张最小代码块图解。它按会话保存，可与超管模式同时开启，不影响子代理上报的完整结果。扩展也可以用 `api.register_quick_action` 往同一槽位注册自定义按钮与会话开关，见 [扩展开发手册](docs/extensions.md)。

`--agent` 缺省是内置 profile `default`: 工作区读写、搜索与命令. 也可以传外部声明文件, 或放在 `cwd/.agents/agents/<名字>.py` 与 `~/.agents/agents/<名字>.py`.

扩展目录可以用 `--extension <目录>` 重复指定, 也可以写在 `AgentProfile.extensions` 里; `~/.tao/extensions` 存在时会自动加载. 写法见 [扩展开发手册](docs/extensions.md).

会话默认写在 `~/.tao/sessions`. 定时任务库是 `<cwd>/.tao/schedule.json`, 本地 IM 在 `<cwd>/.tao/im`. 模型表的内置文件是 `src/ai/providers/models.json`, 用户覆盖在 `~/.tao/models.json` (`TAO_MODELS_FILE` 可改路径). 外部 SSE 默认 `ag-ui`, 内置网页用 `tao/v1`. 见 [存储、中继、MCP 与领域配置](docs/deployment.md).

`run` 与 `serve` 在拿到真实流工厂时启动后台宿主, 投递定时任务和 IM. `print` 只提供工具, 不跑这个宿主.

## 文档

- 给后来的 agent 看的入口: `AGENTS.md`
- 文档地图: `docs/README.md`
- 分层说明: `docs/A0.md` 到 `docs/A11.md`

开发流见 `PERSONAL.md`, 全部任务见 `justfile`.
