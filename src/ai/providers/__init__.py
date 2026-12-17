"""供应商层. 外部只从这里取入口与错误类型."""

from . import config, faux, openai, registry
from .config import ModelInfo, ProviderConfig, ProviderError
from .faux import FauxStep, FauxStream
from .registry import create_stream, list_providers

__all__ = (
    "FauxStep",
    "FauxStream",
    "ModelInfo",
    "ProviderConfig",
    "ProviderError",
    "config",
    "create_stream",
    "faux",
    "list_providers",
    "openai",
    "registry",
)
