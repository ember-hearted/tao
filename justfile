# 任务入口 —— `just --list` 查看全部
# 与 pre-commit 的检查保持一致: 本地手动跑用 just, 门禁用 hooks
default:
    @just --list

# ---- lint (含自动修复) ----
lint-py:
    uv --directory . run ruff check --fix .
    uv --directory . run ruff format .
lint: lint-py


# ---- 类型检查 ----
typecheck-py:
    uv --directory . run pyright
typecheck: typecheck-py


# ---- 单元测试 ----
test-py:
    uv --directory . run pytest
test: test-py

# ---- 前端行为测试 (node --test, 无依赖) ----
web-test:
    node --test tests/js/*.js

# ---- 前端端到端校验: 对临时 serve 实例跑; 会新建/改名/删除一个临时会话 ----
web-verify url:
    node scripts/verify_web_ui.mjs --url {{url}} --mutate


# ---- 文档一致性 ----
# A*.md 索引/小节、A0 规范集合数量、README 引用是否存在
docs-check:
    uv --directory . run python scripts/check_docs.py


# ---- 提交时文档同步 ----
# staged 有 src/ 改动但 docs/、README.md、AGENTS.md 都没改时失败, 并给出建议文档.
# 确不需要改文档: TAO_DOCS_SKIP="原因(至少 5 个字符)" git commit ...
# 不进 check: 它依赖 staged 状态, 只用于手动预览与 commit 钩子.
docs-sync-check:
    uv --directory . run python scripts/check_docs_sync.py


# ---- 依赖安全审计 ----
# 需要能访问 pypi.org 或 api.osv.dev. 本机出网被拦, 所以不进默认门禁.
audit-py:
    uv --directory . run pip-audit --timeout 5
audit: audit-py


# ---- 全量检查(本地可离线跑) ----
check: lint typecheck docs-check test

# 完整门禁: 在 check 之外再跑依赖审计, 需要出网
check-full: check audit


# ---- dev: A1 事件序列演示 ----
dev:
    uv --directory . run python scripts/demo_a1.py

# ---- 真模型 e2e: 读 ~/.dsh/.credentials.yaml 的 refs 段, 需要内网可达 ----
e2e:
    uv --directory . run python scripts/e2e_model.py

# 真模型工具调用 e2e: 模型自己决定用 read 读哪个文件
e2e-tool:
    uv --directory . run python scripts/e2e_tool.py

# 真模型跨进程续跑: just e2e-session <会话文件> "<问题>", 连跑两次
# 路径用正斜杠更稳: just 的 sh 会吃掉反斜杠
e2e-session path question:
    uv --directory . run python scripts/e2e_session.py "{{path}}" "{{question}}"

# 真模型写类工具 e2e: write -> edit -> bash 三步
e2e-write:
    uv --directory . run python scripts/e2e_write.py

# ---- 应用层: 一次性打印模式 ----
# 只打印助手文本, 工具状态走 stderr. 默认只读; 写与执行分别加开关.
print prompt:
    uv run python -m app.main print "{{prompt}}"

# 续跑已有会话文件: just print-session <会话文件> "<问题>"
print-session path prompt:
    uv run python -m app.main print --session "{{path}}" "{{prompt}}"

# ---- 应用层: 行式 REPL ----
# 同一进程连续对话; 缺省每次新建 .tao/sessions/YYYYMMDD-HHMMSS.jsonl, /quit 或 EOF 退出.
run:
    uv run python -m app.main run

# 续跑: 接最近一个会话文件; 会话目录为空则新建时间戳文件
run-continue:
    uv run python -m app.main run --continue

# 新会话: 时间戳文件, 不删旧文件 (与缺省等价, 保留给习惯 --new 的人)
run-new:
    uv run python -m app.main run --new

# ---- 应用层: Web 外壳 ----
# 127.0.0.1:8000 起 HTML 前端与 SSE 后端; 会话规则与 run 相同 (缺省新建时间戳文件).
serve:
    uv run python -m app.main serve --port 8000

# 续最近一个会话: just serve-continue
serve-continue:
    uv run python -m app.main serve --port 8000 --continue

# ---- 开发流: 分支模式 (不用 worktree) ----
# 在主工作区开分支 -> 开发 -> 提 PR; 偏好正本见 PERSONAL.md
branch name:
    git switch -c {{ name }}
