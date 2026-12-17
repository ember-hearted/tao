"""内置 coding 领域 profile: 只声明读写执行与搜索工具, 通用能力由 GeneralAgent 装配."""

from __future__ import annotations

from coding.tools.bash import BashTool
from coding.tools.edit import EditTool
from coding.tools.find import FindTool
from coding.tools.grep import GrepTool
from coding.tools.ls import LsTool
from coding.tools.read import ReadTool
from coding.tools.write import WriteTool
from runtime.profile import AgentProfile


def build_profile() -> AgentProfile:
    return AgentProfile(
        name="coding",
        description="编码领域: 读写文件, 执行命令与搜索代码.",
        tools=(
            ReadTool(),
            BashTool(),
            EditTool(),
            WriteTool(),
            GrepTool(),
            FindTool(),
            LsTool(),
        ),
    )


__all__ = ("build_profile",)
