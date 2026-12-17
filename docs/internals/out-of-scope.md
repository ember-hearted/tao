# 范围外

这些是当前明确不做的事.

- 不把工作区工具放进 `agent`. `workspace` 只提供工具, `agent` 不导入它.
- 不给模型一个删除任务树的工具. Web 上的整树完成走 `TeamBoard.delete`, 留墓碑.
- `print` 不启动 `AgentHost`, 因此不在一次性打印里投递定时任务和 IM.
- `.tao/skills` 不是技能默认根. 默认根只有 `~/.agents/skills` 与 `cwd/.agents/skills`.
- 核心包不内置第二个领域. 知识库或其它领域用外部 `AgentProfile`.
