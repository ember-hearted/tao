import base64
import codecs
import ntpath
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_CHUNK = 64 * 1024
_SCAN = 8 * 1024 * 1024
_IMAGE_LIMIT = 5 * 1024 * 1024
_IMAGES = {
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    ".webp": ("image/webp", (b"RIFF",)),
}
_BLOCKED = {
    ".tao",
    ".git",
    ".env",
    ".ssh",
    ".aws",
    ".gnupg",
    ".npmrc",
    ".netrc",
    ".git-credentials",
}
_CONTROLS = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class Preview:
    kind: str
    data: str
    offset: int
    next_offset: int | None
    size: int
    line: int
    mime: str
    path: str


class PreviewError(ValueError):
    pass


def _check_parts(relative: Path) -> None:
    for part in relative.parts:
        name = part.casefold()
        if (
            name == ".."
            or name in _BLOCKED
            or name.startswith(".env.")
            or name.endswith((".pem", ".key", ".p12", ".pfx"))
            or ":" in part
            or ntpath.isreserved(part)
        ):
            raise PreviewError("不允许访问此路径")


def _target(root: Path, path: str) -> tuple[Path, str]:
    path = path.replace("\\", "/")
    if not path or len(path) > 4096 or path.startswith("//") or "\0" in path:
        raise PreviewError("无效的文件路径")
    requested = Path(path)
    if requested.anchor and not requested.is_absolute():
        raise PreviewError("无效的文件路径")
    root = root.resolve(strict=True)
    relative = (root / requested).relative_to(root)
    _check_parts(relative)
    target = root
    for part in relative.parts:
        target /= part
        if target.is_symlink() or target.is_junction():
            raise PreviewError("不支持访问链接")
    target = target.resolve(strict=True)
    relative = target.relative_to(root)
    _check_parts(relative)
    return target, relative.as_posix()


def resolve_file(root: Path, path: str) -> tuple[Path, str]:
    """预览与系统打开共用: 会话根内的普通文件, 禁敏感路径、链接与特殊文件."""
    try:
        target, relative = _target(root, path)
        if not stat.S_ISREG(target.stat().st_mode):
            raise PreviewError("只能打开普通文件")
        return target, relative
    except FileNotFoundError:
        raise PreviewError("文件不存在") from None
    except PermissionError:
        raise PreviewError("无法访问文件") from None
    except PreviewError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("文件不存在或无法访问") from None


def resolve_directory(root: Path, path: str) -> tuple[Path, str]:
    """按同一套边界解析会话根内的目录, 供打开文件所在目录使用."""
    try:
        target, relative = _target(root, path)
        if not target.is_dir():
            raise PreviewError("只能打开目录")
        return target, relative
    except FileNotFoundError:
        raise PreviewError("目录不存在") from None
    except PermissionError:
        raise PreviewError("无法访问目录") from None
    except PreviewError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("目录不存在或无法访问") from None


def containing_directory(root: Path, path: str) -> Path:
    """文件打不开时退回的目录: 路径本身是目录就用它, 否则用它的父目录."""
    try:
        return resolve_directory(root, path)[0]
    except PreviewError as error:
        raw = path.replace("\\", "/")
        parent = Path(raw).parent
        try:
            return resolve_directory(root, parent.as_posix() or ".")[0]
        except PreviewError:
            raise error from None


def _line_start(stream: BinaryIO, line: int, size: int) -> int:
    remaining = line - 1
    pos = 0
    while remaining and pos < min(size, _SCAN):
        block = stream.read(min(_CHUNK, size - pos))
        if not block:
            break
        count = block.count(b"\n")
        if count >= remaining:
            tail = block.split(b"\n", remaining)[-1]
            return pos + len(block) - len(tail)
        remaining -= count
        pos += len(block)
    if remaining:
        if pos >= _SCAN and pos < size:
            raise PreviewError("行号超出扫描范围。请从头查看")
        raise PreviewError("行号超出文件范围")
    return pos


def _align(stream: BinaryIO, offset: int, size: int) -> int:
    if offset == size:
        return offset
    start = max(0, offset - 3)
    stream.seek(start)
    window = stream.read(offset - start + 1)
    index = offset - start
    if len(window) <= index:
        raise PreviewError("文件已变化。请重新读取")
    if window.endswith(b"\r\n"):
        return offset - 1
    while index and window[index] & 0xC0 == 0x80:
        index -= 1
    return start + index


def _text(stream: BinaryIO, path: str, size: int, offset: int, line: int | None) -> Preview:
    if offset or (line or 1) > 1:
        if _CONTROLS.search(stream.read(4096)):
            raise PreviewError("不支持预览二进制文件")
        stream.seek(0)
    if not offset:
        line = line or 1
        offset = _line_start(stream, line, size)
    else:
        offset = _align(stream, offset, size)
        if line is None:
            if offset > _SCAN:
                raise PreviewError("请提供续读行号")
            line = 1
            stream.seek(0)
            for pos in range(0, offset, _CHUNK):
                line += stream.read(min(_CHUNK, offset - pos)).count(b"\n")
    stream.seek(offset)
    length = min(_CHUNK + 1, size - offset)
    block = stream.read(length)
    if len(block) != length:
        raise PreviewError("文件已变化。请重新读取")
    limit = _CHUNK
    if len(block) > _CHUNK:
        boundary = block.rfind(b"\n", _CHUNK // 2, _CHUNK)
        if boundary >= 0:
            limit = boundary + 1
        elif block[_CHUNK - 1 :] == b"\r\n":
            limit -= 1
    data = block[:limit]
    if _CONTROLS.search(data):
        raise PreviewError("不支持预览二进制文件")
    try:
        text, used = codecs.utf_8_decode(data, "strict", len(block) <= _CHUNK)
    except UnicodeDecodeError:
        raise PreviewError("仅支持 UTF-8 文本和常用图片") from None
    end = offset + used
    return Preview(
        "text", text, offset, end if end < size else None, size, line, "text/plain", path
    )


def read_preview(root: Path, path: str, *, offset: int = 0, line: int | None = None) -> Preview:
    """首次按行定位。续读时带上行号和字节偏移量, 不再扫描前文。"""
    if offset < 0 or (line is not None and line < 1):
        raise PreviewError("无效的偏移量或行号")
    target, relative = resolve_file(root, path)
    try:
        info = target.stat()
        with target.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
                raise PreviewError("文件已变化。请重新读取")
            size = opened.st_size
            if offset > size:
                raise PreviewError("偏移量超出文件范围")
            image = _IMAGES.get(target.suffix.lower())
            if image is None:
                return _text(stream, relative, size, offset, line)
            if size > _IMAGE_LIMIT:
                raise PreviewError("图片不能超过 5 MB")
            mime, signatures = image
            raw = stream.read(size)
            if len(raw) != size:
                raise PreviewError("文件已变化。请重新读取")
            if not raw.startswith(signatures) or (mime == "image/webp" and raw[8:12] != b"WEBP"):
                raise PreviewError("图片格式不匹配")
            encoded = base64.b64encode(raw).decode("ascii")
            return Preview("image", encoded, 0, None, size, 1, mime, relative)
    except PreviewError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("文件不存在或无法访问") from None
