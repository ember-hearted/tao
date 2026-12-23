"""Web 外壳. 职责按文件拆开: 路由在 server, 业务面在 handlers, SSE 接线在 sse,
具体线协议与注册表在 formats; 通用事件缓冲与帧格式协议在 ai/sse.

main 只从这里取 serve 子命令需要的入口与选项.
"""

from .formats import (
    DEFAULT_FORMAT,
    TaoTranslator,
    WireFormat,
    create_format,
    format_names,
    register_format,
)
from .handlers import (
    BUILTIN_COMMANDS,
    DEFAULT_PORT,
    HOST,
    CommandEntry,
    ServeOptions,
    SessionSwitch,
    WebApp,
    WebRequestError,
)
from .server import (
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_IMAGES,
    MAX_REQUEST_BYTES,
    WebRequestHandler,
    WebServer,
    run_web,
)

__all__ = (
    "BUILTIN_COMMANDS",
    "DEFAULT_FORMAT",
    "DEFAULT_PORT",
    "HOST",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_IMAGES",
    "MAX_REQUEST_BYTES",
    "CommandEntry",
    "ServeOptions",
    "SessionSwitch",
    "TaoTranslator",
    "WebApp",
    "WebRequestError",
    "WebRequestHandler",
    "WebServer",
    "WireFormat",
    "create_format",
    "format_names",
    "register_format",
    "run_web",
)
