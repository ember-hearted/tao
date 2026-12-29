"""供应商层. 外部只从这里取入口与错误类型."""

from ..message import RunIssue
from . import anthropic, config, faux, openai, registry
from .config import ModelInfo, ProviderConfig, ProviderError
from .faux import FauxStep, FauxStream
from .registry import create_stream, list_providers


def run_failure(error: Exception) -> RunIssue:
    """适配器已分类的故障原样传递。其它运行异常不触发请求重试。"""
    if isinstance(error, ProviderError):
        return error.issue
    return RunIssue(phase="failed", code="RUNTIME", message=str(error)[:300] or "运行失败")


__all__ = (
    "FauxStep",
    "FauxStream",
    "ModelInfo",
    "ProviderConfig",
    "ProviderError",
    "anthropic",
    "config",
    "create_stream",
    "faux",
    "list_providers",
    "openai",
    "registry",
    "run_failure",
)
