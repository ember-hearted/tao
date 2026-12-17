# learn

> 本仓库文档是可复刻手册: 目标不是记录变更日志, 而是让后来的 agent 按 `docs/A0.md` 到 `docs/A11.md` 的顺序重建这套 harness。阶段单篇是主路径。

自建 agent harness 的实验项目. 按 pi 的分层, 从一条最窄纵切往外长. 源码分 `ai`、`agent`、`runtime`、`coding`、`app` 五个顶层包: `runtime` 是工程底座与通用 agent (`GeneralAgent`), `coding` 只剩编码领域工具, `app` 是应用层与组合根; 工程分层 `runtime` -> `agent` -> `ai`, `coding` 也坐在 `agent` 上, `app` 坐在四层之上。

工程规则由 my-init 模板渲染 (copier). agent 入口是 `AGENTS.md`, 规矩正本在 `.agents/rules/`, 决策记录在 `docs/adr/`.

## 快速开始

依赖与解释器由 uv 管理, 首次 `uv sync`. 唯一运行依赖是 pillow.

```powershell
just check                      # lint + typecheck + docs-check + test, 本地可离线跑
just run                        # 行式 REPL, 每次新建时间戳会话
just serve                      # Web 外壳, 缺省 127.0.0.1:8000
just print "用一句话说明你是哪个模型"   # 一次性打印
F:\space\learn\learn.cmd serve  # 任意目录启动: 工作区 = 当前目录
```

领域 agent 只需声明 `AgentProfile` (系统提示、工具、按工具审批), 用 `--agent <名字或路径>` 运行; 定时任务与 IM 作为通用能力随 `run`/`serve` 的后台宿主投递。Web 顶栏的会话概览可只读查看子代理、定时任务与任务树。全部任务见 `justfile`; 各入口参数与示例见 `AGENTS.md`、`docs/A8.md` 与 `docs/A11.md`。


## 文档

- 复刻主路径: `docs/A0.md` 到 `docs/A11.md`
- 文档地图、复刻顺序、约定: `docs/README.md`
- 总清单与能力索引: `docs/plan.md`
- 范围外登记: `docs/internals/out-of-scope.md`
- 当前门禁数字与项目概况: `AGENTS.md`

开发用分支: `git switch -c <名字>`; 不强制 worktree, 也不拦截 main 提交.
