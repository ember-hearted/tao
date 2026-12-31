"""网页与本机客户端共用的消息输入边界。"""

import base64
import binascii
import re
from dataclasses import dataclass

from ai.message import ImageContent, JsonValue
from workspace.tools.read import MAX_IMAGE_BYTES

MAX_REQUEST_BYTES = 32 << 20
MAX_IMAGES = 4
MAX_FILES = 8
MAX_FILE_BYTES = 10 << 20
IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


class WebRequestError(Exception):
    """处理器能给前端一个明确状态码的请求错误。"""

    def __init__(self, status: int, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    def payload(self) -> dict[str, JsonValue]:
        body: dict[str, JsonValue] = {"error": str(self)}
        if self.code is not None:
            body["code"] = self.code
        return body


@dataclass(frozen=True, slots=True)
class FileUpload:
    name: str
    data: bytes

    def __post_init__(self) -> None:
        if self.name in ("", ".", "..") or re.search(r'[\x00-\x1f<>:"/\\|?*]', self.name):
            raise WebRequestError(400, "附件文件名无效, 请重命名后重试")


def _items(raw: JsonValue, field: str, limit: int, unit: str) -> list[dict[str, JsonValue]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise WebRequestError(400, f"{field} 必须是数组")
    if len(raw) > limit:
        raise WebRequestError(400, f"一次最多 {limit} {unit}")
    items: list[dict[str, JsonValue]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise WebRequestError(400, f"{field}[{index}] 必须是对象")
        items.append(item)
    return items


def _data(data: JsonValue, field: str, limit: int) -> tuple[str, bytes]:
    if not isinstance(data, str) or not data:
        raise WebRequestError(400, f"{field}.data 必须是非空 base64 字符串")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise WebRequestError(400, f"{field}.data 不是合法 base64") from error
    if len(decoded) > limit:
        raise WebRequestError(400, f"{field} 超过 {limit // (1024 * 1024)}MB 上限")
    return data, decoded


def chat_request(
    payload: dict[str, JsonValue],
) -> tuple[str, tuple[ImageContent, ...], tuple[FileUpload | str, ...]]:
    images: list[ImageContent] = []
    for i, item in enumerate(_items(payload.get("images"), "images", MAX_IMAGES, "张图片")):
        mime = item.get("mime_type")
        if not isinstance(mime, str) or mime not in IMAGE_MIMES:
            raise WebRequestError(400, f"images[{i}] 的 mime_type 不支持: {mime!r}")
        data, _ = _data(item.get("data"), f"images[{i}]", MAX_IMAGE_BYTES)
        images.append(ImageContent(data=data, mime_type=mime))

    files: list[FileUpload | str] = []
    for i, item in enumerate(_items(payload.get("files"), "files", MAX_FILES, "个附件")):
        if "id" in item:
            ident = item["id"]
            if not isinstance(ident, str) or len(ident) != 32 or "data" in item:
                raise WebRequestError(400, "附件引用无效")
            files.append(ident)
            continue
        name = item.get("name")
        mime = item.get("mime_type", "application/octet-stream")
        if not isinstance(name, str) or not name.strip():
            raise WebRequestError(400, f"files[{i}].name 必须是非空字符串")
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not isinstance(mime, str) or not mime.strip():
            raise WebRequestError(400, f"files[{i}].mime_type 必须是字符串")
        _, decoded = _data(item.get("data"), f"files[{i}]", MAX_FILE_BYTES)
        files.append(FileUpload(name=name, data=decoded))

    text = payload.get("text")
    if not isinstance(text, str):
        raise WebRequestError(400, "text 必须是字符串")
    if not text.strip() and not images and not files:
        raise WebRequestError(400, "text 必须是非空字符串")
    return text, tuple(images), tuple(files)
