import codecs
import ntpath
import os
import posixpath
import re
import stat
import tarfile
import zipfile
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree

_CHUNK = 64 * 1024
_HEAD = 64 * 1024
_SCAN = 8 * 1024 * 1024
_STRUCTURED_LIMIT = 512 * 1024
_WIDE_LIMIT = 8 * 1024 * 1024
_DOCUMENT_LIMIT = 512 * 1024
_ENTRY_LIMIT = 8 * 1024 * 1024
_DOCUMENT_INPUT_LIMIT = 16 * 1024 * 1024
_ARCHIVE_ENTRIES = 2000
_SHEET_LIMIT = 10
_XLSX_ROWS = 500
_XLSX_COLUMNS = 50
_SLIDE_LIMIT = 100
_TRUNCATED = "\n\n…(内容已截断)"
_PNG = b"\x89PNG\r\n\x1a\n"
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
_TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_ACCENTED = re.compile(r"[\u00c0-\u00ff]")
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}")
_STRUCTURED = {
    ".csv": ("csv", "text/csv"),
    ".tsv": ("tsv", "text/tab-separated-values"),
    ".json": ("json", "application/json"),
}
_DOCUMENT_MIMES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".zip": "application/zip",
    ".tar": "application/x-tar",
    ".tar.gz": "application/gzip",
    ".tgz": "application/gzip",
    ".tar.bz2": "application/x-bzip2",
    ".tbz2": "application/x-bzip2",
    ".tar.xz": "application/x-xz",
    ".txz": "application/x-xz",
}
_DOCUMENT_SUFFIXES = tuple(sorted(_DOCUMENT_MIMES, key=len, reverse=True))
_AUDIO_MIMES = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
    ".wma": "audio/x-ms-wma",
    ".mid": "audio/midi",
    ".midi": "audio/midi",
}
_VIDEO_MIMES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ogv": "video/ogg",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".3gp": "video/3gpp",
}
_ENCODING_CHAIN = {
    "utf-8": ("utf-8", "gb18030", "latin-1"),
    "gb18030": ("gb18030", "latin-1"),
    "latin-1": ("latin-1",),
}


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


@dataclass(frozen=True, slots=True)
class RawFile:
    target: Path
    path: str
    kind: str
    mime: str
    size: int
    mtime_ns: int
    dev: int
    ino: int

    @property
    def etag(self) -> str:
        return f'"{self.size:x}-{self.mtime_ns:x}"'

    @property
    def modified(self) -> float:
        return self.mtime_ns / 1_000_000_000


class PreviewError(ValueError):
    pass


class MissingFile(PreviewError):
    pass


class _StaleLine(PreviewError):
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
        raise MissingFile("文件不存在") from None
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


def _open_file(root: Path, path: str) -> tuple[Path, str, BinaryIO, os.stat_result]:
    target, relative = resolve_file(root, path)
    try:
        info = target.stat()
        stream = target.open("rb")
    except FileNotFoundError:
        raise PreviewError("文件不存在") from None
    except PermissionError:
        raise PreviewError("无法访问文件") from None
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("文件不存在或无法访问") from None
    try:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or not stat.S_ISREG(opened.st_mode):
            raise PreviewError("文件已变化。请重新读取")
        return target, relative, stream, opened
    except BaseException:
        stream.close()
        raise


def _binary_preview(path: str, size: int, sample: bytes = b"") -> Preview:
    data = "\n".join(sample[i : i + 16].hex(" ") for i in range(0, len(sample), 16))
    return Preview("binary", data, 0, None, size, 1, "application/octet-stream", path)


def _bom_encoding(head: bytes) -> tuple[str, int] | None:
    if head.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        return "utf-32", 4
    if head.startswith(b"\xef\xbb\xbf"):
        return "utf-8", 3
    if head.startswith(b"\xff\xfe"):
        return "utf-16", 2
    if head.startswith(b"\xfe\xff"):
        return "utf-16", 2
    return None


def _latin_plausible(head: bytes) -> bool:
    if not _ACCENTED.search(head.decode("latin-1")):
        return False
    try:
        text = codecs.getincrementaldecoder("gb18030")("strict").decode(head, final=False)
    except UnicodeDecodeError:
        return True
    non_ascii = [char for char in text if ord(char) > 0x7F]
    if not non_ascii:
        return True
    if any(_CJK.fullmatch(char) is None for char in non_ascii):
        return True
    if _CJK_RUN.search(text):
        return False
    high = sum(1 for byte in head if byte >= 0x80)
    return high * 5 <= len(non_ascii) * 6


def _detect_encoding(head: bytes) -> tuple[str, int] | None:
    if _CONTROLS.search(head):
        return None
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(head, final=False)
    except UnicodeDecodeError:
        pass
    else:
        return "utf-8", 0
    try:
        codecs.getincrementaldecoder("gb18030")("strict").decode(head, final=False)
    except UnicodeDecodeError:
        return "latin-1", 0
    return ("latin-1" if _latin_plausible(head) else "gb18030"), 0


def _text_encoding(head: bytes) -> tuple[str, int] | None:
    bom = _bom_encoding(head)
    return bom if bom is not None else _detect_encoding(head)


def _decode_any(raw: bytes) -> tuple[str, str, int] | None:
    bom = _bom_encoding(raw)
    if bom is not None:
        encoding, bom_len = bom
        try:
            text = raw.decode("utf-8-sig") if encoding == "utf-8" else raw.decode(encoding)
        except UnicodeDecodeError:
            return None
        if _TEXT_CONTROLS.search(text):
            return None
        return text, encoding, bom_len
    if _CONTROLS.search(raw):
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        if _TEXT_CONTROLS.search(text):
            return None
        return text, "utf-8", 0
    try:
        text = raw.decode("gb18030")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
        if _TEXT_CONTROLS.search(text):
            return None
        return text, "latin-1", 0
    encoding = "latin-1" if _latin_plausible(raw) else "gb18030"
    if encoding == "latin-1":
        text = raw.decode("latin-1")
    if _TEXT_CONTROLS.search(text):
        return None
    return text, encoding, 0


def _decode_chunk(data: bytes, encoding: str, final: bool) -> tuple[str, int] | None:
    for candidate in _ENCODING_CHAIN.get(encoding, (encoding,)):
        if candidate == "utf-8":
            try:
                text, used = codecs.utf_8_decode(data, "strict", final)
            except UnicodeDecodeError:
                continue
            return text, used
        decoder = codecs.getincrementaldecoder(candidate)("strict")
        try:
            text = decoder.decode(data, final=final)
        except UnicodeDecodeError:
            continue
        pending, _ = decoder.getstate()
        return text, len(data) - len(pending)
    return None


def _line_start(stream: BinaryIO, line: int, size: int) -> int:
    stream.seek(0)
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
        raise _StaleLine("行号超出文件范围")
    return pos


def _align_utf8(stream: BinaryIO, offset: int, size: int) -> int:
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


def _consumed_bytes(stream: BinaryIO, start: int, end: int, encoding: str) -> int | None:
    decoder = codecs.getincrementaldecoder(encoding)("strict")
    stream.seek(start)
    remaining = end - start
    while remaining:
        block = stream.read(min(_CHUNK, remaining))
        if not block:
            raise PreviewError("文件已变化。请重新读取")
        try:
            decoder.decode(block, final=False)
        except UnicodeDecodeError:
            return None
        remaining -= len(block)
    pending, _ = decoder.getstate()
    return (end - start) - len(pending)


def _align_gb18030(stream: BinaryIO, offset: int, size: int) -> int:
    if offset == size or offset == 0:
        return offset
    start = max(0, offset - _CHUNK)
    stream.seek(start)
    window = stream.read(offset - start)
    if len(window) != offset - start:
        raise PreviewError("文件已变化。请重新读取")
    newline = window.rfind(b"\n")
    if newline >= 0:
        anchor = start + newline + 1
    elif start == 0 or offset <= _SCAN:
        anchor = 0
    else:
        return offset
    used = _consumed_bytes(stream, anchor, offset, "gb18030")
    return offset if used is None else anchor + used


def _align(stream: BinaryIO, offset: int, size: int, encoding: str) -> int:
    if encoding == "utf-8":
        return _align_utf8(stream, offset, size)
    if encoding == "gb18030":
        return _align_gb18030(stream, offset, size)
    return offset


def _text(
    stream: BinaryIO,
    path: str,
    size: int,
    offset: int,
    line: int | None,
    encoding: str,
    bom: int,
) -> Preview:
    if not offset:
        line = line or 1
        offset = _line_start(stream, line, size)
    else:
        offset = _align(stream, offset, size, encoding)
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
        return _binary_preview(path, size)
    decoded = _decode_chunk(data, encoding, len(block) <= _CHUNK)
    if decoded is None:
        return _binary_preview(path, size)
    text, used = decoded
    if offset == 0 and encoding == "utf-8" and bom:
        text = text.removeprefix("\ufeff")
    end = offset + used
    return Preview(
        "text", text, offset, end if end < size else None, size, line, "text/plain", path
    )


def _slice_lines(text: str, line: int) -> str:
    if line <= 1:
        return text
    start = 0
    for _ in range(line - 1):
        index = text.find("\n", start)
        if index < 0:
            raise _StaleLine("行号超出文件范围")
        start = index + 1
    return text[start:]


def _weak_magic(head: bytes, suffix: str, suffixes: tuple[str, ...]) -> bool:
    return suffix in suffixes or _CONTROLS.search(head) is not None


def _image_mime(head: bytes, suffix: str) -> str | None:
    if head.startswith(_PNG):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM") and _weak_magic(head, suffix, (".bmp",)):
        return "image/bmp"
    if head.startswith((b"\x00\x00\x01\x00", b"\x00\x00\x02\x00")) and _weak_magic(
        head, suffix, (".ico", ".cur")
    ):
        return "image/x-icon"
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def _media_kind(target: Path, head: bytes) -> tuple[str, str] | None:
    suffix = target.suffix.lower()
    if head.startswith(b"%PDF-"):
        return "pdf", "application/pdf"
    image = _image_mime(head, suffix)
    if image is not None:
        return "image", image
    if suffix == ".svg" and b"<svg" in head.lower():
        return "image", "image/svg+xml"
    if head.startswith(b"RIFF") and len(head) >= 12:
        form = head[8:12]
        if form == b"WAVE":
            return "audio", "audio/wav"
        if form == b"AVI ":
            return "video", "video/x-msvideo"
    if head.startswith(b"OggS") and _weak_magic(head, suffix, (".ogg", ".oga", ".ogv", ".opus")):
        if suffix == ".ogv":
            return "video", "video/ogg"
        return "audio", "audio/ogg"
    if head.startswith(b"fLaC") and _weak_magic(head, suffix, (".flac",)):
        return "audio", "audio/flac"
    if (
        head.startswith(b"FORM")
        and head[8:12] == b"AIFF"
        and _weak_magic(head, suffix, (".aif", ".aiff"))
    ):
        return "audio", "audio/aiff"
    if head.startswith(b"ID3") and _weak_magic(head, suffix, (".mp3",)):
        return "audio", "audio/mpeg"
    if head.startswith(b"FLV") and _weak_magic(head, suffix, (".flv",)):
        return "video", "video/x-flv"
    if head.startswith(b"\x1aE\xdf\xa3"):
        if suffix == ".webm":
            return "video", "video/webm"
        if suffix == ".mkv":
            return "video", "video/x-matroska"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"F4A "):
            return "audio", "audio/mp4"
        if brand == b"qt  ":
            return "video", "video/quicktime"
        if brand in (b"isom", b"iso2", b"mp41", b"mp42", b"M4V ", b"avc1", b"3gp4", b"3gp5"):
            return "video", "video/mp4"
    if suffix in _AUDIO_MIMES:
        return "audio", _AUDIO_MIMES[suffix]
    if suffix in _VIDEO_MIMES:
        return "video", _VIDEO_MIMES[suffix]
    return None


def _document_mime(name: str) -> str | None:
    lower = name.lower()
    for suffix in _DOCUMENT_SUFFIXES:
        if lower.endswith(suffix):
            return _DOCUMENT_MIMES[suffix]
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first_child(node: ElementTree.Element, name: str) -> ElementTree.Element | None:
    for child in node:
        if _local(child.tag) == name:
            return child
    return None


def _text_content(node: ElementTree.Element, skip: frozenset[str] = frozenset()) -> str:
    parts: list[str] = []

    def walk(current: ElementTree.Element) -> None:
        name = _local(current.tag)
        if name in skip:
            return
        if name == "t":
            parts.append(current.text or "")
            return
        for child in current:
            walk(child)

    walk(node)
    return "".join(parts)


def _contains_doctype(data: bytes) -> bool:
    candidates = [data.lower()]
    for encoding in ("utf-8", "utf-16", "utf-32"):
        try:
            candidates.append(data.decode(encoding).lower().encode())
        except UnicodeDecodeError:
            continue
    return any(b"<!doctype" in item or b"<!entity" in item for item in candidates)


def _xml_root(data: bytes) -> ElementTree.Element:
    if _contains_doctype(data):
        raise ValueError("XML declarations are not allowed")
    return ElementTree.fromstring(data)


def _read_zip_entry(archive: zipfile.ZipFile, name: str) -> bytes:
    info = archive.getinfo(name)
    if info.file_size > _ENTRY_LIMIT:
        raise ValueError("entry too large")
    with archive.open(info) as stream:
        data = stream.read(_ENTRY_LIMIT + 1)
    if len(data) > _ENTRY_LIMIT:
        raise ValueError("entry too large")
    return data


def _escape_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _markdown_table(rows: list[list[str]]) -> str:
    cleaned = [[_escape_cell(cell) for cell in row] for row in rows if row]
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    if width == 0:
        return ""
    padded = [row + [""] * (width - len(row)) for row in cleaned]
    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    lines.extend("| " + " | ".join(row) + " |" for row in padded[1:])
    return "\n".join(lines)


def _docx_paragraph(node: ElementTree.Element, *, headings: bool = True) -> str:
    parts: list[str] = []

    def walk(current: ElementTree.Element) -> None:
        name = _local(current.tag)
        if name == "t":
            parts.append(current.text or "")
        elif name == "tab":
            parts.append("\t")
        elif name in ("br", "cr"):
            parts.append("\n")
        for child in current:
            walk(child)

    walk(node)
    text = "".join(parts)
    if not headings or not text:
        return text
    heading = 0
    props = _first_child(node, "pPr")
    style = _first_child(props, "pStyle") if props is not None else None
    value = style.get("val") if style is not None else None
    if value:
        match = re.search(r"(?:heading|标题)\s*([1-6])", value, re.IGNORECASE)
        if match:
            heading = int(match.group(1))
    return f"{'#' * heading} {text}" if heading else text


def _docx_table(node: ElementTree.Element) -> str:
    rows: list[list[str]] = []
    for row_node in node:
        if _local(row_node.tag) != "tr":
            continue
        cells: list[str] = []
        for cell_node in row_node:
            if _local(cell_node.tag) != "tc":
                continue
            paragraphs: list[str] = []
            for paragraph in cell_node.iter():
                if _local(paragraph.tag) == "p":
                    text = _docx_paragraph(paragraph, headings=False)
                    if text:
                        paragraphs.append(text)
            cells.append(" ".join(paragraphs))
        rows.append(cells)
    return _markdown_table(rows)


def _extract_docx(stream: BinaryIO) -> str:
    stream.seek(0)
    with zipfile.ZipFile(stream) as archive:
        root = _xml_root(_read_zip_entry(archive, "word/document.xml"))
    body = _first_child(root, "body")
    if body is None:
        raise ValueError("document body missing")
    blocks: list[str] = []
    for child in body:
        name = _local(child.tag)
        if name == "p":
            blocks.append(_docx_paragraph(child))
        elif name == "tbl":
            blocks.append(_docx_table(child))
    return "\n\n".join(block for block in blocks if block).strip()


def _xlsx_shared_strings(archive: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    root = _xml_root(_read_zip_entry(archive, "xl/sharedStrings.xml"))
    return [
        _text_content(child, frozenset({"rPh", "phoneticPr"}))
        for child in root
        if _local(child.tag) == "si"
    ]


def _resolve_zip_path(base: str, target: str) -> str:
    target = target.replace("\\", "/")
    if target.startswith("/"):
        return target.lstrip("/")
    return posixpath.normpath(posixpath.join(base, target))


def _xlsx_sheets(archive: zipfile.ZipFile, names: set[str]) -> list[tuple[str, str]]:
    if "xl/workbook.xml" not in names:
        return []
    root = _xml_root(_read_zip_entry(archive, "xl/workbook.xml"))
    rels: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rel_root = _xml_root(_read_zip_entry(archive, "xl/_rels/workbook.xml.rels"))
        for node in rel_root:
            if _local(node.tag) != "Relationship":
                continue
            ident, target = node.get("Id"), node.get("Target")
            if ident and target:
                rels[ident] = target
    sheets: list[tuple[str, str]] = []
    index = 0
    for node in root.iter():
        if _local(node.tag) != "sheet":
            continue
        index += 1
        name = node.get("name") or f"Sheet {index}"
        rel_id = next((value for key, value in node.attrib.items() if _local(key) == "id"), None)
        target = rels.get(rel_id) if rel_id is not None else None
        path = (
            _resolve_zip_path("xl", target)
            if target is not None
            else f"xl/worksheets/sheet{index}.xml"
        )
        sheets.append((name, path))
        if len(sheets) >= _SHEET_LIMIT:
            break
    return sheets


def _column_index(reference: str) -> int | None:
    match = re.match(r"([A-Za-z]+)", reference)
    if not match:
        return None
    if len(match.group(1)) > 3:
        return None
    index = 0
    for char in match.group(1).upper():
        index = index * 26 + ord(char) - 64
    return index - 1


def _xlsx_cell(cell: ElementTree.Element, shared: list[str]) -> str:
    kind = cell.get("t", "n")
    value = ""
    inline = ""
    for child in cell:
        name = _local(child.tag)
        if name == "v":
            value = child.text or ""
        elif name == "is":
            inline = _text_content(child)
    if kind == "s":
        try:
            index = int(value)
        except ValueError:
            return ""
        return shared[index] if 0 <= index < len(shared) else ""
    if kind == "inlineStr":
        return inline
    if kind == "b":
        return "TRUE" if value == "1" else "FALSE" if value == "0" else value
    return value


def _xlsx_rows(root: ElementTree.Element, shared: list[str]) -> list[list[str]]:
    sheet_data = next((node for node in root.iter() if _local(node.tag) == "sheetData"), None)
    if sheet_data is None:
        return []
    rows: list[list[str]] = []
    for row_node in sheet_data:
        if len(rows) >= _XLSX_ROWS:
            break
        if _local(row_node.tag) != "row":
            continue
        cells: dict[int, str] = {}
        next_column = 0
        for cell in row_node:
            if _local(cell.tag) != "c":
                continue
            reference = cell.get("r")
            column = _column_index(reference) if reference else None
            if column is None:
                column = next_column
            next_column = column + 1
            if column < _XLSX_COLUMNS:
                cells[column] = _xlsx_cell(cell, shared)
        if cells:
            width = min(max(cells) + 1, _XLSX_COLUMNS)
            rows.append([cells.get(index, "") for index in range(width)])
    return rows


def _extract_xlsx(stream: BinaryIO) -> str:
    stream.seek(0)
    with zipfile.ZipFile(stream) as archive:
        names = set(archive.namelist())
        shared = _xlsx_shared_strings(archive, names)
        sheets = _xlsx_sheets(archive, names)
        if not sheets:
            raise ValueError("worksheets missing")
        sections: list[str] = []
        total = 0
        consumed = 0
        for name, path in sheets:
            size = archive.getinfo(path).file_size
            if consumed + size > _DOCUMENT_INPUT_LIMIT:
                break
            consumed += size
            root = _xml_root(_read_zip_entry(archive, path))
            table = _markdown_table(_xlsx_rows(root, shared)) or "(空)"
            section = f"## {name}\n\n{table}"
            sections.append(section)
            total += len(section.encode("utf-8"))
            if total > _DOCUMENT_LIMIT:
                break
    return "\n\n".join(sections)


def _extract_pptx(stream: BinaryIO) -> str:
    stream.seek(0)
    with zipfile.ZipFile(stream) as archive:
        slides: list[tuple[int, str]] = []
        for name in archive.namelist():
            match = re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
            if match:
                slides.append((int(match.group(1)), name))
        if not slides:
            raise ValueError("slides missing")
        slides = sorted(slides)[:_SLIDE_LIMIT]
        sections: list[str] = []
        total = 0
        consumed = 0
        for index, name in slides:
            size = archive.getinfo(name).file_size
            if consumed + size > _DOCUMENT_INPUT_LIMIT:
                break
            consumed += size
            root = _xml_root(_read_zip_entry(archive, name))
            paragraphs: list[str] = []
            for node in root.iter():
                if _local(node.tag) != "p":
                    continue
                text = _text_content(node).strip()
                if text:
                    paragraphs.append(text)
            body = "\n\n".join(paragraphs)
            section = f"## 幻灯片 {index}" + (f"\n\n{body}" if body else "")
            sections.append(section)
            total += len(section.encode("utf-8"))
            if total > _DOCUMENT_LIMIT:
                break
    return "\n\n".join(sections)


def _archive_listing(entries: list[tuple[str, int, bool]]) -> str:
    lines: list[str] = []
    for name, size, is_dir in entries[:_ARCHIVE_ENTRIES]:
        suffix = "/" if is_dir else ""
        lines.append(f"- {name}{suffix} ({size} bytes)")
    if len(entries) > _ARCHIVE_ENTRIES:
        lines.append("- …(还有更多条目)")
    return "\n".join(lines) if lines else "(空归档)"


def _extract_zip_listing(stream: BinaryIO) -> str:
    stream.seek(0)
    with zipfile.ZipFile(stream) as archive:
        entries = [
            (info.filename, info.file_size, info.is_dir())
            for info in islice(archive.infolist(), _ARCHIVE_ENTRIES + 1)
        ]
    return _archive_listing(entries)


def _extract_tar_listing(stream: BinaryIO) -> str:
    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r:*") as archive:
        entries = [
            (member.name, member.size, member.isdir())
            for member in islice(archive, _ARCHIVE_ENTRIES + 1)
        ]
    return _archive_listing(entries)


def _cap_document(text: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= _DOCUMENT_LIMIT:
        return text
    budget = _DOCUMENT_LIMIT - len(_TRUNCATED.encode("utf-8"))
    return encoded[:budget].decode("utf-8", "ignore") + _TRUNCATED


def _extract_document(name: str, stream: BinaryIO) -> str | None:
    lower = name.lower()
    try:
        if lower.endswith(".docx"):
            return _extract_docx(stream)
        if lower.endswith(".xlsx"):
            return _extract_xlsx(stream)
        if lower.endswith(".pptx"):
            return _extract_pptx(stream)
        if lower.endswith(".zip"):
            return _extract_zip_listing(stream)
        if lower.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
            return _extract_tar_listing(stream)
    except Exception:
        return None
    return None


def read_preview(root: Path, path: str, *, offset: int = 0, line: int | None = None) -> Preview:
    """首次按行定位。续读时带上行号和字节偏移量, 不再扫描前文。"""
    return _read_preview(root, path, offset, line, binary_hex=False)


def read_position(root: Path, path: str, *, offset: int, line: int) -> Preview:
    """Only retry an initial line lookup that reached EOF, never a continuation."""
    try:
        return _read_preview(root, path, offset, line, binary_hex=True)
    except _StaleLine:
        if offset or line <= 1:
            raise
        return _read_preview(root, path, 0, 1, binary_hex=True)


def _read_preview(
    root: Path, path: str, offset: int, line: int | None, *, binary_hex: bool
) -> Preview:
    if offset < 0 or (line is not None and line < 1):
        raise PreviewError("无效的偏移量或行号")
    target, relative, stream, info = _open_file(root, path)
    try:
        with stream:
            size = info.st_size
            if offset > size:
                raise PreviewError("偏移量超出文件范围")
            document_mime = _document_mime(target.name)
            if document_mime is not None:
                text = _extract_document(target.name, stream)
                if text is None:
                    return _binary_preview(relative, size)
                return Preview(
                    "document",
                    _cap_document(text),
                    0,
                    None,
                    size,
                    1,
                    document_mime,
                    relative,
                )
            head = stream.read(min(size, _HEAD))
            media = _media_kind(target, head)
            if media is not None:
                kind, mime = media
                return Preview(kind, "", 0, None, size, 1, mime, relative)
            suffix = target.suffix.lower()
            structured = _STRUCTURED.get(suffix)
            if structured is not None and size <= _STRUCTURED_LIMIT:
                stream.seek(0)
                raw = stream.read()
                if len(raw) != size:
                    raise PreviewError("文件已变化。请重新读取")
                decoded = _decode_any(raw)
                if decoded is None:
                    return _binary_preview(relative, size)
                text, _, _ = decoded
                kind, mime = structured
                return Preview(kind, text, 0, None, size, 1, mime, relative)
            bom = _bom_encoding(head)
            if bom is not None and bom[0] in ("utf-16", "utf-32"):
                if size > _WIDE_LIMIT:
                    return _binary_preview(relative, size)
                stream.seek(0)
                raw = stream.read()
                if len(raw) != size:
                    raise PreviewError("文件已变化。请重新读取")
                decoded = _decode_any(raw)
                if decoded is None:
                    return _binary_preview(relative, size)
                text, _, _ = decoded
                requested = line or 1
                return Preview(
                    "text",
                    _slice_lines(text, requested),
                    0,
                    None,
                    size,
                    requested,
                    "text/plain",
                    relative,
                )
            encoding = _text_encoding(head)
            if encoding is None:
                return _binary_preview(relative, size, head[:512] if binary_hex else b"")
            if offset and encoding[0] == "utf-8" and head.isascii():
                stream.seek(offset)
                probe = stream.read(min(_HEAD, size - offset))
                alternative = _detect_encoding(probe) if probe else None
                if alternative is not None:
                    encoding = alternative
            name, bom_length = encoding
            return _text(stream, relative, size, offset, line, name, bom_length)
    except PreviewError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("文件不存在或无法访问") from None


def read_raw(root: Path, path: str) -> RawFile:
    """原始字节只能给图片、PDF、音视频和未知二进制; 文本与文档不直出."""
    target, relative, stream, info = _open_file(root, path)
    try:
        with stream:
            size = info.st_size
            identity = (info.st_dev, info.st_ino)

            def result(kind: str, mime: str) -> RawFile:
                return RawFile(
                    target,
                    relative,
                    kind,
                    mime,
                    size,
                    info.st_mtime_ns,
                    *identity,
                )

            if _document_mime(target.name) is not None:
                raise PreviewError("此文件类型不支持直接读取")
            head = stream.read(min(size, _HEAD))
            media = _media_kind(target, head)
            if media is not None:
                kind, mime = media
                return result(kind, mime)
            encoding = _text_encoding(head)
            if encoding is None:
                return result("binary", "application/octet-stream")
            if encoding[0] in ("utf-16", "utf-32"):
                if size > _WIDE_LIMIT:
                    return result("binary", "application/octet-stream")
                stream.seek(0)
                raw = stream.read()
                if len(raw) != size:
                    raise PreviewError("文件已变化。请重新读取")
                if _decode_any(raw) is None:
                    return result("binary", "application/octet-stream")
            raise PreviewError("此文件类型不支持直接读取")
    except PreviewError:
        raise
    except (OSError, ValueError, RuntimeError):
        raise PreviewError("文件不存在或无法访问") from None
