"""Web 附件引用。只在与已有消息格式的边界使用磁盘路径。"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ai.message import JsonValue


class Upload(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def data(self) -> bytes: ...


@dataclass(frozen=True, slots=True)
class Attachment:
    id: str
    name: str

    @property
    def filename(self) -> str:
        return f"{self.id}-{self.name}"

    def wire(self) -> dict[str, JsonValue]:
        return {"id": self.id, "name": self.name}


def store(
    root: Path, uploads: Sequence[Upload | str], known: Mapping[str, Attachment]
) -> list[Attachment]:
    created: list[Path] = []
    stored: list[Attachment] = []
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for upload in uploads:
            if isinstance(upload, str):
                ref = known.get(upload)
                if ref is None:
                    raise ValueError("当前会话没有这个附件")
                path = root / ref.filename
                if path.is_symlink() or not path.is_file():
                    raise ValueError("附件已失效, 请重新上传")
            else:
                ref = Attachment(uuid4().hex, upload.name)
                path = root / ref.filename
                with path.open("xb") as target:
                    created.append(path)
                    target.write(upload.data)
            stored.append(ref)
    except (OSError, ValueError):
        for path in created:
            with contextlib.suppress(OSError):
                path.unlink()
        raise
    return stored


def manifest(root: Path, files: Sequence[Attachment]) -> str:
    if not files:
        return ""
    lines = [f"- {item.name}: {root / item.filename}" for item in files]
    return "<attachments>\n" + "\n".join(lines) + "\n</attachments>"


def restore(root: Path, body: str, source: str) -> list[Attachment]:
    """只认 Web 追加在用户原文之后的完整清单, 不能把粘贴的文本当成上传。"""
    before, marker, tail = body.rpartition("<attachments>\n")
    if not marker or (before and not before.endswith("\n\n")):
        return []
    prefix = before.removesuffix("\n\n")
    if prefix != source and not (source and prefix.endswith("\n\n" + source)):
        return []
    files: list[Attachment] = []
    for row in tail.split("\n")[:-1]:
        name, _, path = row.removeprefix("- ").partition(": ")
        if not name or re.search(r'[\x00-\x1f<>:"/\\|?*]', name):
            return []
        key = Path(path).name[:32]
        if not re.fullmatch("[0-9a-f]{32}", key):
            return []
        files.append(Attachment(key, name))
    return files if manifest(root, files) == marker + tail else []
