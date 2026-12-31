"""领域 agent 的声明面.

一个领域 agent 只声明自己的业务系统提示, 工具与按工具的审批要求; 通用能力
(扩展, 技能, 上下文, 会话, 压缩, 任务板, 子代理, 定时任务, IM 等) 由
GeneralAgent 装配, 领域文件不需要改运行时或外壳.

外部领域 agent 是一个 Python 文件 (或含 agent.py 的目录), 定义
build_profile() 或 profile = AgentProfile(...). 文件只允许依赖 ai 与 agent
的公开接口, 不能反向导入 app 或 workspace.

"""

from __future__ import annotations

import importlib.util
import itertools
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from types import ModuleType

from ai.tool import Tool

from .jobs import JobPolicy
from .permissions import ToolApproval as ToolApproval

# 领域声明的工具审批要求:
# - allow: 直接执行, 绕过按类别触发的确认;
# - ask: 执行前必须得到确认, 没有确认通道的外壳直接拒绝;
# - deny: 永远拒绝.
TOOL_APPROVALS: tuple[ToolApproval, ...] = ("allow", "ask", "deny")

_MODULE_PREFIX = "tao_profile_"
_counter = itertools.count(1)


def _empty_approvals() -> dict[str, ToolApproval]:
    return {}


class ProfileError(ValueError):
    """领域 agent 声明或加载不合规."""


class ContextMode(Enum):
    """请求保留完整上下文, 或仅保留最近几轮原文和窗外摘要."""

    FULL = auto()
    SLIDING = auto()


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentProfile:
    """一个领域 agent 的全部业务声明.

    system 是业务系统提示, 替换默认 preamble; 空白表示沿用内置默认提示.
    tools 是该领域自己注册的工具; 通用工具由装配层追加, 重名会在 Runtime
    构造时报错. approvals 按工具名声明审批要求, 可以覆盖通用工具.
    skills / extensions 是该领域自带的技能根与扩展目录; 外壳的命令行参数
    显式给出时以命令行为准 (skills) 或合并 (extensions).
    """

    name: str
    description: str = ""
    system: str = ""
    tools: Sequence[Tool] = ()
    approvals: Mapping[str, ToolApproval] = field(default_factory=_empty_approvals)
    skills: Sequence[str | Path] | None = None
    extensions: Sequence[str | Path] = ()
    context_mode: ContextMode = ContextMode.FULL
    window_size: int | None = None  # 保留原文的用户轮数, 含当前轮.
    subagents: bool = True
    team: bool = True
    schedule: bool = True
    im: bool = True
    mcp: bool = True
    workspace_notes: bool = False
    jobs: JobPolicy | None = field(default_factory=JobPolicy)

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ProfileError("AgentProfile.name 不能为空")
        if type(self.context_mode) is not ContextMode:
            raise ProfileError("context_mode 请使用 ContextMode.FULL 或 ContextMode.SLIDING")
        if self.context_mode is ContextMode.SLIDING:
            if type(self.window_size) is not int or self.window_size <= 0:
                raise ProfileError("ContextMode.SLIDING 必须提供正整数 window_size (用户轮数)")
        elif self.window_size is not None:
            raise ProfileError("window_size 仅适用于 ContextMode.SLIDING")
        names = [tool.name for tool in self.tools]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ProfileError(f"工具名重复: {', '.join(duplicates)}")
        for tool_name, approval in self.approvals.items():
            if not tool_name.strip():
                raise ProfileError("approvals 的工具名不能为空")
            if approval not in TOOL_APPROVALS:
                raise ProfileError(
                    f"工具 {tool_name} 的审批要求只能是 allow, ask 或 deny, 收到 {approval!r}"
                )


def profile_from_module(module: ModuleType, *, origin: str = "") -> AgentProfile:
    """从模块对象取声明: 优先 build_profile(), 其次 profile 变量."""
    raw_builder = getattr(module, "build_profile", None)
    if callable(raw_builder):
        try:
            value = raw_builder()
        except Exception as error:
            raise ProfileError(
                f"{origin or module.__name__}: build_profile() 失败: {error}"
            ) from error
    else:
        value = getattr(module, "profile", None)
    if not isinstance(value, AgentProfile):
        raise ProfileError(
            f"{origin or module.__name__}: 必须定义 build_profile() 返回 AgentProfile, "
            "或设置 profile = AgentProfile(...)"
        )
    return value


def load_profile(path: str | Path) -> AgentProfile:
    """按文件路径或目录加载领域 agent 声明.

    目录按 agent.py, profile.py 的顺序找入口; 文件必须是 Python 源码. 加载失败
    统一转成 ProfileError, 不把导入细节泄漏给外壳.
    """
    target = Path(path)
    if target.is_dir():
        found = next(
            (
                candidate
                for candidate in (target / "agent.py", target / "profile.py")
                if candidate.is_file()
            ),
            None,
        )
        if found is None:
            raise ProfileError(f"目录里没有 agent.py 或 profile.py: {target}")
        target = found
    if not target.is_file():
        raise ProfileError(f"找不到领域 agent 文件: {target}")
    module_name = f"{_MODULE_PREFIX}{target.stem}_{next(_counter)}"
    try:
        spec = importlib.util.spec_from_file_location(module_name, target)
        if spec is None or spec.loader is None:
            raise ProfileError(f"无法为领域 agent 建立模块加载器: {target}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    except ProfileError:
        raise
    except Exception as error:
        raise ProfileError(
            f"加载领域 agent 失败 {target}: {type(error).__name__}: {error}"
        ) from error
    return profile_from_module(module, origin=str(target))


__all__ = (
    "TOOL_APPROVALS",
    "AgentProfile",
    "ContextMode",
    "ProfileError",
    "ToolApproval",
    "load_profile",
    "profile_from_module",
)
