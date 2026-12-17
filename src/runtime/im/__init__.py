"""IM 能力: 平台无关的持久消息库, 适配器协议, 文件适配器与 im_* 工具.

助手输出默认私有: 外部消息进来后由宿主驱动目标会话, 模型要对外发声必须显式调用
im_send / im_reply. 平台接入只实现 ImAdapter 协议 (收事件与发消息), 不改变本包
的存储与工具.
"""

from .adapters import FileImAdapter, ImAdapter
from .model import ImError, ImInbound, ImMessage, ImReceipt
from .service import ImService
from .tools import ImHistoryTool, ImReadTool, ImReplyTool, ImSendTool

__all__ = (
    "FileImAdapter",
    "ImAdapter",
    "ImError",
    "ImHistoryTool",
    "ImInbound",
    "ImMessage",
    "ImReadTool",
    "ImReceipt",
    "ImReplyTool",
    "ImSendTool",
    "ImService",
)
