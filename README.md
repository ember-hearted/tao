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
| `src/app` | print、行式 REPL、Web | `ai`、`agent`、`workspace` |

## 安装

```powershell
uv sync
uv tool install --python 3.14 --editable ".[server]"
git config commit.template .gitmessage
pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

- 运行依赖 pillow. Windows 另有 pywin32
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
| `serve` | 缺省 `127.0.0.1:8000`. 有流工厂时 `run` / `serve` 启动宿主 |
| `--agent` | 缺省 `default`. 声明文件, 或 `cwd` / `~` 下 `.agents/agents/<名字>.py` |
| `--approval` | `ask`、`allow`、`read-only`. 未传则读 `~/.tao/settings.json` 的 `approval`, 没有则 `ask` |
| 审批 | `y` 允许, 回车拒绝. 网页显示名字、目录、参数. 「仅本次允许」执行, 「拒绝」不改设置. 提问不授权. [说明](docs/internals/ask-user.md) |

## 路径

| 项 | 位置 |
| --- | --- |
| 会话 / 任务 / IM | `~/.tao/sessions` / `<cwd>/.tao/schedule.json` / `<cwd>/.tao/im` |
| 模型 / 凭据 | `src/ai/providers/models.json`, 覆盖 `~/.tao/models.json` (`TAO_MODELS_FILE`) / `~/.dsh/.credentials.yaml` |
| 扩展 / 流 | `--extension` 可重复, 或 `AgentProfile.extensions`. `~/.tao/extensions` 自动加载. SSE `ag-ui`, 网页 `tao/v1` |

## Web

- 添加工作区可填绝对路径, 或点「选择文件夹」打开系统文件夹选择框. 「添加并打开」. 「新标签页」开第二个工作区, 各目录独立. 切换不停原任务. 重启「重新打开」. 仅本机可信目录. 见 [A8](docs/A8.md)
- `/plan <目标>`: 本轮只查看、存计划、提问. 点击输入框上方的进度定位到任务树，悬停查看详情。会话概览中可单独查看时间线。 「调整计划」「按计划执行」先写入草稿. 见 [A10](docs/A10.md)
- 用户消息可编辑重发。运行中按 Enter 排队，取用前可以编辑、插队或移除。
- 输入框内有上下文用量，详细模式下方显示性能与用量。 点数字后, 明细浮在该数字上方, 无遮罩. 再点、点外部或 Esc 关闭. 设置可切简洁. 阶段说明折叠, 正文留最终回复. 有内容只归档. 空会话切换时关闭. 「已归档」可搜索、预览、恢复
- 最多 4 张图, 单张 5MB, png/jpeg/gif/webp, 请求体 32MB. 超管和人话模式见 [A10](docs/A10.md)

## 文档

- `just check`: lint、类型检查、`scripts/check_docs.py`、pytest. `just web-test`: `node --test tests/js/*.js`
- 提交 `.gitmessage`. PR `.github/pull_request_template.md`. 开发流 [PERSONAL.md](PERSONAL.md). 任务 `justfile`
- [AGENTS.md](AGENTS.md). [docs/README.md](docs/README.md). [A0](docs/A0.md) 至 [A11](docs/A11.md). [扩展](docs/extensions.md). [部署](docs/deployment.md)
