# 参与贡献

感谢你关注 tao。本文说明本地开发、检查和提交约定；架构与不变量见 [AGENTS.md](AGENTS.md)，项目介绍与使用方式见 [README.md](README.md)。

## 开发环境

需要 Python 3.13+ 与 [uv](https://docs.astral.sh/uv/)；运行前端测试还需要 Node.js。推荐使用 [just](https://github.com/casey/just) 执行项目任务。

```bash
git clone https://github.com/ember-hearted/tao.git
cd tao
uv sync --extra server
```

`--extra server` 安装 Web 与服务端所需依赖。新增依赖后请提交更新后的 `uv.lock`。

`uv sync` 只在仓库下创建 `.venv`，不会安装或覆盖全局 `tao`。本地源码版用 `uv run ...`、`just ...` 或 `uv run tao web --port 8001` 运行，验证 Web 时避开全局服务默认的 8000 端口。不要把 `uv tool install --editable` 当作本地开发步骤，它会让全局 `tao` 跟随当前源码。

## 检查与测试

- `just check`：运行 lint、类型检查、`scripts/check_docs.py`、`scripts/check_comments.py` 和 pytest。lint 可能自动修复文件，提交前请复核改动。
- `just web-test`：运行 `node --test tests/js/*.js`。
- 开发时可先运行相关测试，例如 `uv run pytest --no-cov tests/test_docs.py`；推送前确保改动涉及的测试通过，并按 [AGENTS.md](AGENTS.md) 的门禁执行完整检查。
- 新增行为请补测试；修复缺陷请补回归测试，并保留复现步骤。不要在文档中写死测试通过数或覆盖率。
- 不要提交密钥、令牌、密码、私人路径或未脱敏日志；示例配置和测试数据请使用占位值。

## 提交与 PR

- 提交信息遵循 Conventional Commits，格式与示例见 [.gitmessage](.gitmessage)，例如 `docs: 说明本地构建方式`。标题使用 `type(scope): subject`；`fix`、`perf`、`refactor` 等类型按模板补充正文。
- 一个 PR 只做一件事，避免混入无关重构或格式化。
- 创建 PR 时使用 [.github/pull_request_template.md](.github/pull_request_template.md)，按其中的章节说明原因、改动、范围、权衡、影响和验证结果。未验证的项请如实标注。
- 修复类 PR 请附修复前后的对比，说明现象、成因和复测方式。

## 问题与安全

- 缺陷和功能建议请使用 [issue 模板](.github/ISSUE_TEMPLATE/)。提交前先搜索已有 issue，并移除日志、配置和截图中的密钥、令牌、私人路径等敏感信息。
- 安全漏洞不要创建公开 issue，请按 [SECURITY.md](SECURITY.md) 私下报告。
- 参与本社区请遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
