"""应用层. 一次性打印模式是当前唯一的外壳.

本包坐在四层之上: 允许导入 ai, agent, runtime 与 coding, 反向导入不允许.
凭据读取与命令行入口都在这里, 不塞进 runtime 或 agent 的语义.
"""

__all__: tuple[str, ...] = ()
