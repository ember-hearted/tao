<p align="center">
  <img src="src/app/static/tau.svg" width="88" height="88" alt="τ">
</p>

# tao

通用 agent. 在本地工作区读文件、改文件、跑命令、搜索内容.

## 布局

```text
src/ai          消息、工具契约、流、事件、供应商. 不依赖其它包
src/agent       核心运行时. 只依赖 ai
src/workspace   工作区工具: read、write、edit、bash、ls、grep、find. 只依赖 ai
src/app         print、行式 REPL 与 Web. 依赖上面三个包
```

`agent` 与 `workspace` 只导入 `ai`. `app` 可以导入这三者. `workspace` 不导入 `agent`.

## 安装

解释器与依赖由 uv 管理. 运行依赖是 pillow. Windows 另有 pywin32.

```powershell
uv sync
uv tool install --python 3.14 --editable ".[server]"
```

第二条把 `tao` 装到 `~/.local/bin`, 并直接使用当前仓库代码. 工作区是启动时的当前目录. `uv tool update-shell` 可以把 `~/.local/bin` 加进 PATH.

未安装全局命令时, 仓库内可用 `tao.cmd`.

克隆或换机器后再执行一次:

```powershell
git config commit.template .gitmessage
pre-commit install --hook-type pre-commit --hook-type pre-push --hook-type commit-msg
```

## 使用

```powershell
tao print "你好"
tao run
tao serve
just print "用一句话说明你是哪个模型"
just run
just serve
```

`print` 打印一轮助手文本. `run` 是行式 REPL, 缺省新建时间戳会话. `serve` 缺省监听 `127.0.0.1:8000`. `--continue` 续最近一个未归档会话.

`--agent` 缺省是内置 profile `default`. 也可以传声明文件, 或使用 `cwd/.agents/agents/<名字>.py` 与 `~/.agents/agents/<名字>.py`.

`--approval` 取 `ask`、`allow` 或 `read-only`. 未传该参数时, 读 `~/.tao/settings.json` 的 `approval`. 文件里没有该值时用 `ask`. 网页在输入区上方显示待批工具的名字、目录和参数. 「仅本次允许」才执行. 「拒绝」不修改审批设置. 终端输入 `y` 允许, 回车拒绝. 提问可以回答或跳过. 回答提问不会授权工具. 见 [提问与单次审批](docs/internals/ask-user.md).

### Web

本机打开 `tao serve` 后, 点侧栏「新对话」上方的目录名, 输入另一个已存在目录的绝对路径, 或点「选择文件夹」打开系统文件管理器. 选中的目录会填入路径并打开. 也可以选择「添加并打开」. 点「新标签页」可以同时看两个工作区. 每个已打开的目录有自己的会话和运行状态. 切换目录不停止原来的任务. 重启后点「重新打开」恢复附加工作区. 只有本机可以添加工作区. 只添加可信目录.

发送 `/plan <目标或调整要求>` 时, 本轮只查看资料、保存计划或提问. 本轮不改项目文件, 不跑命令, 不派单. 点输入框上方的计划进度, 查看目标、下一步和每项验收标准. 「调整计划」和「按计划执行」先写入草稿. 发送后才生效. 计划保存在当前会话里.

输入框下方显示轮次、步数、生成速度、总 token 和缓存命中率. 点数字后, 明细浮在该数字上方, 没有遮罩. 再点一次、点外面或按 Esc 关闭. 浮层里是模型耗时、工具耗时、平均首个输出耗时, 以及输入、输出和缓存明细. 「设置 → 常规 → 性能与用量」可切到简洁显示.

同一轮里, 工具调用之前的阶段说明随过程折叠. 正文保留最终回复.

有内容的会话只归档, 不删除记录. 空会话是临时草稿, 不能归档, 切换时自动关闭. 侧栏「已归档」可以搜索、只读预览或恢复.

一轮最多 4 张图. 单张 5MB. MIME 为 png、jpeg、gif、webp. 请求体上限 32MB.

会话默认写在 `~/.tao/sessions`. 定时任务库是 `<cwd>/.tao/schedule.json`. 本地 IM 在 `<cwd>/.tao/im`. 内置模型表是 `src/ai/providers/models.json`. 用户覆盖写在 `~/.tao/models.json`. `TAO_MODELS_FILE` 可改这个路径. 凭据默认读 `~/.dsh/.credentials.yaml`. 外部 SSE 默认 `ag-ui`. 内置网页用 `tao/v1`. 见 [部署说明](docs/deployment.md).

`run` 与 `serve` 在有真实流工厂时启动后台宿主, 投递定时任务和 IM. `print` 可以创建和查看定时任务, 也可以操作 IM. `print` 不调用 `AgentHost.start`.

扩展目录用 `--extension <目录>` 重复指定, 或写在 `AgentProfile.extensions` 里. `~/.tao/extensions` 存在时自动加载. 见 [扩展开发手册](docs/extensions.md).

输入框上方可以打开超管模式和人话模式. 见 [子代理与任务板](docs/A10.md).

## 开发

```powershell
just check
just web-test
```

`just check` 包含 lint、类型检查、`scripts/check_docs.py` 和 pytest. `just web-test` 等于 `node --test tests/js/*.js`. 包边界、场景阅读和当前门禁数字见 [AGENTS.md](AGENTS.md).

提交信息用 Conventional Commits. 正文要求见 `.gitmessage`. PR 正文按 `.github/pull_request_template.md`. 开发流见 [PERSONAL.md](PERSONAL.md). 全部任务见 `justfile`.

## 文档

- [AGENTS.md](AGENTS.md): 给后来的 agent
- [docs/README.md](docs/README.md): 文档地图
- [docs/A0.md](docs/A0.md) 至 [docs/A11.md](docs/A11.md): 分层说明
