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
# 全量测试用 xdist 拉满核心; 单文件调试直接 uv run pytest <路径>.
test-py:
    uv --directory . run pytest -n auto
test: test-py

# ---- 前端行为测试 (node --test, 无依赖) ----
web-test:
    node --test tests/js/*.js

# ---- 前端端到端校验: 对临时 serve 实例跑; 会新建/改名/删除一个临时会话 ----
web-verify url:
    node scripts/verify_web_ui.mjs --url {{url}} --mutate


# ---- 文档一致性 ----
# 本地链接、门禁数字、markdown 白名单与入口文档行数
docs-check:
    uv --directory . run python scripts/check_docs.py

alias docs-sync-check := docs-check


# ---- 注释卫生 ----
# src/ 下禁止装饰分隔注释, 并限制纯注释行密度
comments-check:
    uv --directory . run python scripts/check_comments.py


# ---- 依赖安全审计 ----
# 需要能访问 pypi.org 或 api.osv.dev. 本机出网被拦, 所以不进默认门禁.
audit-py:
    uv --directory . run pip-audit --timeout 5
audit: audit-py


# ---- 全量检查(本地可离线跑) ----
check: lint typecheck docs-check comments-check test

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

# ---- 开发流: 推送 ----
# git push 在 pre-push 前已连上远端, 全量检查约 3 分钟, 用 SSH 保活避免空闲断线.
# 钩子按公共 git 目录检测, linked worktree 中 .git 是文件, 不能直接看 .git/hooks.
push *args:
    #!/usr/bin/env sh
    set -eu
    hooks="$(git rev-parse --git-path hooks)"
    if [ ! -x "$hooks/pre-push" ]; then
        just check
    fi
    export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh} -o ServerAliveInterval=30 -o ServerAliveCountMax=20"
    git push {{args}}

# 跳过本地 pre-push 钩子, 全量门禁交给 GitHub Actions 在 PR 和 main 上跑.
push-ci *args:
    #!/usr/bin/env sh
    set -eu
    export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh} -o ServerAliveInterval=30 -o ServerAliveCountMax=20"
    git push --no-verify {{args}}

# ---- 开发流: 分支模式 (不用 worktree) ----
# 在主工作区开分支 -> 开发 -> 提 PR; 偏好正本见 PERSONAL.md
branch name:
    git switch -c {{ name }}
