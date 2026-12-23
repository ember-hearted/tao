<p align="center">
  <img src="src/app/static/tau.svg" width="88" height="88" alt="τ">
</p>

# tao

通用 agent. 在本地工作区读文件、改文件、跑命令、搜索内容.

## 布局

| 包 | 职责 | 依赖 |
| --- | --- | --- |
| `src/ai` | 消息、工具契约、流、事件、供应商 | 无 |
| `src/agent` | 核心运行时 | `ai` |
| `src/workspace` | read、write、edit、bash、ls、grep、find | `ai`, 不导入 `agent` |
| `src/app` | print、行式 REPL、Web 服务、TUI、ACP | `ai`、`agent`、`workspace` |

## 安装

```powershell
uv sync
uv tool install --python 3.14 --editable ".[server]"
git config commit.template .gitmessage
pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

- 运行依赖 Pillow 和 Rich。Windows 另需 pywin32。
- 装到 `~/.local/bin`, 用当前仓库代码. 工作区是启动目录. 未安装用 `tao.cmd`
- `uv tool update-shell` 把 `~/.local/bin` 加进 PATH. 后两条在克隆或换机器时执行

## 命令

```powershell
tao print "你好"
tao run
tao serve
just print "用一句话说明你是哪个模型"
just run
just serve
```

| 项 | 说明 |
| --- | --- |
| `print` | 一轮文本. 可创建定时任务, 可操作 IM. 不调用 `AgentHost.start` |
| `run` | 行式 REPL. 缺省新时间戳会话. `--continue` 续最近未归档会话 |
| `serve` 或 `web` | 启动常驻服务和网页，默认地址为 `http://127.0.0.1:8000` |
| `tao`、`tao tui` 或 `tao attach` | 在全屏终端接入已启动的本机服务 |
| `tao acp` | 让编辑器通过标准输入输出接入同一服务，支持 Agent Client Protocol v1 |
| `--agent` | 缺省 `default`. 声明文件, 或 `cwd` / `~` 下 `.agents/agents/<名字>.py` |
| `--approval` | `ask`、`allow`、`bypass`、`read-only`. 未传则读 `~/.tao/settings.json` 的 `approval`, 没有则 `ask` |
| `--sandbox` | 打开可选执行沙箱. 默认关闭. 也可在 Web 设置页、TUI `/settings sandbox on` 或 `~/.tao/settings.json` 写 `"sandbox": true` |
| 审批 | 行式 REPL 输入 `y` 允许, 回车拒绝. 网页显示名字、目录、参数. 「仅本次允许」执行, 「拒绝」不改设置. 提问不授权. `allow` 自动执行普通命令, 点名受保护配置或密钥的 bash 仍要确认. `bypass` 完全放开. [说明](docs/internals/ask-user.md) |

### 在网页、终端和编辑器中接续对话

1. 在项目目录运行 `tao serve`，保持服务运行。打开 <http://127.0.0.1:8000>。
2. 在另一个终端运行 `tao`。输入 `/sessions` 查看会话，输入 `/load 1` 载入列表第一项。按 Ctrl+D 断开终端，任务会继续执行。
3. 在支持 ACP 的编辑器中打开同一目录。把代理命令设为 `tao`，参数设为 `["acp"]`。选择加载已有会话即可接续对话。如果编辑器发起新会话，网页和终端也会切换过去。

在终端输入 `/` 查看命令和技能，按 Tab 补全。Ctrl+J 换行，Enter 发送。用 `/resume` 搜索会话，Ctrl+L 选择模型，Ctrl+O 展开工具结果。更多操作见[终端快捷键](docs/A8.md#终端)。

服务端口或工作区不同，可用 `tao tui --url http://127.0.0.1:9000 --workspace main`。`tao acp` 接受相同参数。详见[客户端与会话](docs/A8.md#客户端与会话)。

## 上下文

在网页、TUI 或 REPL 输入 `/compact` 可立即压缩早期对话。只有自动压缩检查模型窗口的用量阈值。原始消息保存在会话文件里，网页左侧的刻度仍可预览并跳转到早期问答。

注册 Agent 时默认使用完整上下文。要只保留最近 6 轮原文并附上更早的摘要，从 `agent.profile` 导入 `ContextMode`，设置 `AgentProfile(name="reports", context_mode=ContextMode.SLIDING, window_size=6)`。当前提问计为一轮。详见[部署领域 Agent](docs/deployment.md)。

## 路径

| 项 | 位置 |
| --- | --- |
| 会话 / 任务 / IM | `~/.tao/sessions` / `<cwd>/.tao/schedule.json` / `<cwd>/.tao/im` |
| 模型 / 凭据 | `src/ai/providers/models.json`, 覆盖 `~/.tao/models.json` (`TAO_MODELS_FILE`) / `~/.dsh/.credentials.yaml` |
| 扩展 / 流 | `--extension` 可重复, 或 `AgentProfile.extensions`. `~/.tao/extensions` 与 `<cwd>/.tao/extensions` 自动加载. SSE `ag-ui`, 网页 `tao/v1` |

## Web

- 展开过程可按 `Step 1`、`Step 2` 回看之前的步骤。开启人话模式后，主代理在收尾时额外调用一次模型，用人话提炼要点，以图和短标注为主，少用大段文字。可在[会话文件里查看收尾提示](docs/A4.md#查看收尾改写提示)。扩展可用 [`QuickAction(at_loop_end=True)`](docs/extensions.md) 加入同一次改写。

- 添加工作区可填绝对路径, 或点「选择文件夹」打开系统文件夹选择框. 「添加并打开」. 「新标签页」开第二个工作区, 各目录独立. 切换不停原任务. 重启「重新打开」. 仅本机可信目录. 见 [A8](docs/A8.md)
- `/plan <目标>`: 本轮只查看、存计划、提问. 点击输入框上方的进度定位到任务树，悬停查看详情。会话概览中可单独查看时间线。 「调整计划」「按计划执行」先写入草稿. 见 [A10](docs/A10.md)
- 任务执行时可新建或切换会话，原任务继续运行。侧栏显示运行和待确认状态。切回原会话可继续审批。
- 模型、思考档位、超管、人话和扩展快捷模式可在运行中切换，从下一次模型请求生效。当前会话审批模式等本轮和后台任务结束后切换。
- 每段思考默认预览一行。最新一步和工具结果留在外面，下一步有内容时才收起前一步。
- [技能字段](docs/A9.md#技能字段)支持单独控制用户和模型调用，还可填写适用场景、参数提示和元数据。
- 用户消息可用图标重新编辑或重新发送。运行中按 Enter 排队，本轮结束后再发送；取用前可以编辑、插队或移除。插队才会在当前工具批之后插入。
- 输入框内有上下文用量，详细模式下方显示性能与用量。 点数字后, 明细浮在该数字上方, 无遮罩. 再点、点外部或 Esc 关闭. 用量显示可切换简洁模式。 有内容只归档. 空会话切换时关闭. 「已归档」可搜索、预览、恢复
- 最多 4 张图, 单张 5MB, png/jpeg/gif/webp, 请求体 32MB. 超管和人话模式见 [A10](docs/A10.md)

## 文档

- `just check`: lint、类型检查、`scripts/check_docs.py`、pytest. `just web-test`: `node --test tests/js/*.js`
- 提交 `.gitmessage`. PR `.github/pull_request_template.md`. 开发流 [PERSONAL.md](PERSONAL.md). 任务 `justfile`
- [AGENTS.md](AGENTS.md). [docs/README.md](docs/README.md). [A0](docs/A0.md) 至 [A11](docs/A11.md). [扩展](docs/extensions.md). [部署](docs/deployment.md)
