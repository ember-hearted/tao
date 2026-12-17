# tao 文档

这些说明对照当前代码, 按层写清契约和归属. 改对应层时同步这里, 不要把变更日志写进阶段单篇.

## 阶段单篇

- [A0.md](A0.md) 消息、工具契约、流与循环事件
- [A1.md](A1.md) 异步循环、权限与精简 Agent
- [A2.md](A2.md) 模型供应商
- [A3.md](A3.md) 工作区只读工具
- [A4.md](A4.md) 会话、投影与 Runtime
- [A5.md](A5.md) 写工具、命令与上下文裁剪
- [A6.md](A6.md) 系统提示
- [A7.md](A7.md) 上下文压缩
- [A8.md](A8.md) 应用外壳
- [A9.md](A9.md) 扩展、技能与 MCP
- [A10.md](A10.md) 子代理与任务板
- [A11.md](A11.md) 通用装配、定时任务与 IM

会话事件 `EVENT_TYPES` 列 18 类, 定义在 `agent.entry`. 循环事件是另一组, 见 A0.

## 其它

- [adr/0000-template.md](adr/0000-template.md) 决策记录模板
- [plan.md](plan.md) 能力索引
- [providers.md](providers.md) 模型配置
- [extensions.md](extensions.md) 扩展开发手册
- [internals/ask-user.md](internals/ask-user.md) 内置 `ask_user` 与单次审批
- [internals/out-of-scope.md](internals/out-of-scope.md) 明确不做的事
- 仓库入口是 README.md 与 AGENTS.md
