"""定时任务: 持久任务, 规则求值, 到期投递与模型工具.

调度核心不依赖会话或外壳; 投递由调用方提供的异步回调完成, 回调返回实际使用的
会话路径 (新建目标时由宿主分配). 本包只依赖 ai 与标准库.
"""

from .model import (
    ScheduledTask,
    ScheduleError,
    SchedulePrecheck,
    ScheduleTarget,
    ScheduleTiming,
    cron_next,
    parse_cron,
)
from .service import ScheduleService
from .tools import (
    ScheduleCreateTool,
    ScheduleEditTool,
    ScheduleListTool,
    ScheduleViewTool,
)

__all__ = (
    "ScheduleCreateTool",
    "ScheduleEditTool",
    "ScheduleError",
    "ScheduleListTool",
    "SchedulePrecheck",
    "ScheduleService",
    "ScheduleTarget",
    "ScheduleTiming",
    "ScheduleViewTool",
    "ScheduledTask",
    "cron_next",
    "parse_cron",
)
