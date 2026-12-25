<p align="center">
  <img src="docs/assets/banner.svg" width="800" height="220" alt="τ：本地工作区里的通用 agent">
</p>

# τ

通用 agent。在本地工作区读文件、改文件、跑命令、搜索内容。

<p align="center">
  <img alt="Python 3.13+" src="https://img.shields.io/badge/Python-3.13%2B-3776AB?logo=python&logoColor=white">
  <img alt="uv" src="https://img.shields.io/badge/uv-managed-DE5FE9">
  <img alt="just" src="https://img.shields.io/badge/just-tasks-1f6feb">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

## 结构

四层单向依赖：`ai` 不导入上层；`agent` 与 `workspace` 只导入 `ai`；`app` 装配三者。

| 层 | 职责 |
| --- | --- |
| `app` | print / REPL / Web / TUI / ACP 装配 |
| `agent` | 循环、会话、权限 |
| `workspace` | 读写与命令 |
| `ai` | 消息、工具契约、流、供应商 |

`tao` 在启动目录独立运行全屏终端。`tao serve` 启动共享服务，Web、`tao attach` 和 ACP 都连接到它并共享本机会话与工作区。TUI 与 ACP 为开发中 / 实验性。

## 快速开始

1. **安装**（需要 Python 3.13+ 与 [uv](https://docs.astral.sh/uv/)）

```powershell
uv sync
uv tool install --python 3.13 --editable ".[server]"
```

装到 `~/.local/bin`。未安装时可用仓库里的 `tao.cmd`。

2. **配置模型**

把密钥写进 `~/.tao/models.json`，或启动后在网页「设置 → 模型」里改。字段说明见 [docs/providers.md](docs/providers.md)。

3. **启动**

在项目目录运行 `tao`。用 `/resume` 查看这个目录的会话。退出独立终端会停止本次运行中的任务。

要用网页，运行 `tao serve` 后打开 <http://127.0.0.1:8000>。行式对话用 `tao run`。

<details>
<summary>在网页评审改动</summary>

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

</details>

<details>
<summary>CLI 常用命令与运行模式</summary>

| 命令 | 作用 |
| --- | --- |
| `tao print "…"` | 一轮文本，不启动常驻宿主 |
| `tao run` | 行式 REPL。`--continue` 续最近未归档会话 |
| `tao serve` 或 `tao web` | 常驻服务和网页，默认 `http://127.0.0.1:8000` |
| `tao` 或 `tao tui` | 在当前目录独立运行全屏终端（开发中 / 实验性）。`tao tui --continue` 续最近的会话 |
| `tao attach` | 接入已有服务，支持 `--url` 和 `--workspace`。断开后任务继续运行 |
| `tao acp` | 编辑器经标准输入输出接入同一服务（开发中 / 实验性） |

运行中用 `/settings model 供应商/模型` 或 `/settings thinking high`。下一次模型请求就会使用新设置，不打断当前输出。全屏终端还可以按 Ctrl+L 选模型，用 `/approval` 选审批模式。

常用开关：`--agent`（缺省 `default`）、`--approval read-only|workspace-write|bypass|auto-review`、`--sandbox`（实验性）。未配置审批时沿用 `ask`。自动审查是实验功能，可能误放行。详见[审批与提问](docs/internals/ask-user.md)。

</details>

<details>
<summary>本地配置与数据目录（<code>~/.tao/</code>）</summary>

| 项 | 位置 |
| --- | --- |
| 会话 | `~/.tao/sessions` |
| 模型覆盖 | `~/.tao/models.json`（可用 `TAO_MODELS_FILE` 改路径） |
| 设置 | `~/.tao/settings.json` |
| 用户扩展 | `~/.tao/extensions` |
| 项目任务 / IM（实验性） / 扩展 | `<cwd>/.tao/schedule.json`、`<cwd>/.tao/im`、`<cwd>/.tao/extensions` |

内置模型表在 `src/ai/providers/models.json`。凭据也可放在 `~/.dsh/.credentials.yaml`。

</details>

<details>
<summary>开发与检查</summary>

```powershell
just check
just web-test
```

`just check` 跑 lint、类型检查、`scripts/check_docs.py`、`scripts/check_comments.py` 和 pytest。`just web-test` 跑 `node --test tests/js/*.js`。

提交说明用 `.gitmessage`。PR 用 `.github/pull_request_template.md`。本机开发偏好可写在 `PERSONAL.md`，该文件不入库。任务入口是 `justfile`。

</details>

<details>
<summary>文档导航</summary>

- [docs/README.md](docs/README.md) — 文档索引
- [docs/providers.md](docs/providers.md) — 模型配置
- [docs/deployment.md](docs/deployment.md) — 部署、存储、中继、MCP
- [docs/extensions.md](docs/extensions.md) — 扩展开发
- [docs/internals/ask-user.md](docs/internals/ask-user.md) — 提问与单次审批
- [docs/internals/out-of-scope.md](docs/internals/out-of-scope.md) — 明确不做的事
- [AGENTS.md](AGENTS.md) — 分层依赖、不变量与门禁

</details>

## 开源与参与

本项目以 [MIT License](LICENSE) 开源。开发与提交约定见 [CONTRIBUTING.md](CONTRIBUTING.md)，社区行为准则见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)，安全漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。缺陷和功能建议请使用 [issue 模板](.github/ISSUE_TEMPLATE/)。
