<p align="center">
  <img src="docs/assets/banner.svg" width="800" height="220" alt="τ：心诚所至，向阳花开">
</p>

# τ

通用 agent。在本地工作区读文件、改文件、跑命令、搜索内容。

<p align="center">
  <img alt="Python 3.13+" src="https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white">
  <img alt="uv" src="https://img.shields.io/badge/uv-managed-DE5FE9">
  <img alt="just" src="https://img.shields.io/badge/just-tasks-1f6feb">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

## 项目结构

```text
.
├── src
│   ├── app          入口与装配：print / REPL / TUI / Web
│   ├── agent        循环、会话、权限
│   ├── workspace    读写与命令
│   └── ai           消息、工具契约、流、供应商
├── tests            单元测试与前端测试
├── docs             使用与开发文档
├── scripts          发布、检查与基准脚本
├── pyproject.toml   依赖与工具配置
└── justfile         常用任务入口
```

四层单向依赖：`app` 装配 `agent` 与 `workspace`，二者只导入 `ai`；`ai` 不导入上层。

## 快速开始

### 远程安装（全局命令）

需要 [uv](https://docs.astral.sh/uv/), 它会自动装 Python 3.13。安装为全局命令：

```bash
uv tool install "tao-agent[server]"
```

只用 CLI 和网页时去掉 `[server]`, 它只加 MCP、Redis 中继与 Postgres 会话后端。也可以直接从远程 Git 仓库安装（需要 `git`）：

```bash
uv tool install --python 3.13 "tao-agent[server] @ git+https://github.com/ember-hearted/tao.git"
```

工具装在 `~/.local/bin`, `PATH` 里没有它时跑 `uv tool update-shell`。`tao` 命令在任何目录都能用, 会话按目录分开存。升级用 `uv tool upgrade tao-agent`。

### 本地开发（源码仓库）

在仓库里开发时，`uv sync` 只在仓库下创建 `.venv` 供测试和本地运行，**不会**安装或覆盖全局 `tao`：

```bash
uv sync --extra server
uv run pytest
uv run tao web --port 8001
```

源码版用 `uv run tao ...` 或 `uv run python -m app.main ...` 启动；验证 Web 时换一个端口，避免和日常全局 `tao web` 占用的 8000 冲突。不要在仓库里执行 `uv tool install --editable ".[server]"`，它会把全局 `tao` 改成指向当前源码；需要切回发行版时执行 `uv tool install --reinstall "tao-agent[server]"`。Windows 未安装全局命令时，可在仓库内用 `tao.cmd` 临时运行源码。

### 配置模型

把密钥写进 `~/.tao/models.json`，或启动后在网页「设置 → 模型」里改。字段说明见 [模型配置](docs/providers.md)。

### 启动

日常使用已安装的 `tao`：在项目目录运行 `tao tui` 进入独立全屏终端，或用 `tao run` 进入行式对话；用 `/resume` 查看这个目录的会话。要用网页，运行 `tao serve`（别名 `tao web`）后打开 <http://127.0.0.1:8000>。在会话菜单选择「升格为领队」，或在终端输入 `/lead promote`，即可让当前会话[协调工作区里的其他会话](docs/deployment.md#工作区领队)。

## 使用

### 网页评审

打开 **评审**，选择 **工作区变更**、**分支提交** 或 **PR**。工作区变更比较 HEAD 和当前目录，另列未跟踪的文件。分支提交比较主分支分叉点和 HEAD，不含未提交改动。PR 读取当前会话成功提交的 PR 的标题、正文和文件统计，需要本机可用的 `gh`。文件统计最多显示 500 项。会话记录不证明当前版本通过了测试。

点 **让 Agent 生成报告**，核对草稿后发送。回复完成后再打开 **评审**。也可以导入不超过 1 MB 的 JSON。以下是示例，字段值不代表实际测试结果。

```json
{
  "title": "PR #128 用户分页", "revision": "示例提交 abc1234",
  "checks": [{"name":"末页", "expected":"1 条", "actual":"1 条", "status":"pass", "evidence":"示例回放 R1"}],
  "steps": ["用户查询", "服务端截取"], "risk": "取回了整张表",
  "pages": [{"page":2, "rows":["021 陈明"], "received":21, "evidence":"示例查询记录 Q1"}],
  "files": [{"path":"users/query.py", "reason":"分页查询", "scope":"related"}],
  "changes": ["改用数据库分页"]
}
```

`status` 可选 `pass`、`fail`、`unknown`。`scope` 可选 `related`、`extra`、`unknown`。`pages` 可省略，`received` 是数据库返回的行数，未知填 `null`。报告中的证据由提供者声明，网页不执行查询。**要求修改** 只把勾选项加入会话草稿。**通过评审** 只标记当前页面，不会合并或发布。

### CLI 常用命令

| 命令 | 作用 |
| --- | --- |
| `tao print "…"` | 一轮文本，不启动常驻宿主 |
| `tao tui` | 在当前目录启动全屏终端，无需先启动服务 |
| `tao run` | 行式 REPL。`--continue` 续最近未归档会话 |
| `tao serve` 或 `tao web` | 常驻服务和网页，默认 `http://127.0.0.1:8000` |
| `tao attach` | 接入已有服务，支持 `--url` 和 `--workspace`。断开后任务继续运行 |
| `tao im` | 飞书 / Lark IM 常驻入口（实验性） |

运行中用 `/settings model 供应商/模型` 或 `/settings thinking high`。下一次模型请求就会使用新设置，不打断当前输出。

常用开关：`--agent`（缺省 `default`）、`--approval read-only|workspace-write|bypass`。全局默认 `workspace-write`。会话可继承工作区设置，工作区可继承全局设置。详见[审批与提问](docs/internals/ask-user.md)。

### 本地配置与数据目录（`~/.tao/`）

| 项 | 位置 |
| --- | --- |
| 会话 | `~/.tao/sessions/workspaces/<目录标识>`（按工作区目录） |
| 模型配置 | `~/.tao/models.json`（可用 `TAO_MODELS_FILE` 改路径） |
| 设置 | `~/.tao/settings.json` |
| 用户扩展 | `~/.tao/extensions` |
| 项目任务 / 扩展 | `<cwd>/.tao/schedule.json`、`<cwd>/.tao/extensions` |

默认不含供应商，在 `~/.tao/models.json` 或网页「设置 → 模型」里配置。凭据也可放在 `~/.dsh/.credentials.yaml`。

## 开发

### 检查与测试

```bash
just check
just web-test
```

`just check` 跑 lint、类型检查、文档检查、注释检查和 pytest。`just web-test` 跑 `node --test tests/js/*.js`。

提交说明用 [.gitmessage](.gitmessage)，PR 用 [.github/pull_request_template.md](.github/pull_request_template.md)。本机开发偏好可写在 `PERSONAL.md`，该文件不入库；任务入口是 `justfile`。

## 文档

- [文档索引](docs/README.md)
- [模型配置](docs/providers.md)
- [部署、存储、中继、MCP](docs/deployment.md)
- [扩展开发](docs/extensions.md)
- [提问与单次审批](docs/internals/ask-user.md)
- [明确不做的事](docs/internals/out-of-scope.md)
- [AGENTS.md](AGENTS.md) — 分层依赖、不变量与门禁

## 开源与参与

- 许可证：[MIT License](LICENSE)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- 行为准则：[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- 安全策略：[SECURITY.md](SECURITY.md)
- 问题与建议：[issue 模板](.github/ISSUE_TEMPLATE/)
