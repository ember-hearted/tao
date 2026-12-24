"""File references and viewing decisions independent of the chat or HTTP transport."""

from dataclasses import dataclass
from pathlib import Path

from ai.message import JsonValue

from .opener import preferred
from .reader import MissingFile, PreviewError, read_position, resolve_file
from .resolver import find_candidates


@dataclass(frozen=True, slots=True)
class FileSource:
    root: Path
    path: str
    attachment: str | None = None
    display: str = ""

    def reference(self) -> dict[str, JsonValue]:
        if self.attachment:
            return {"attachment": self.attachment}
        return {"path": self.path}

    def preview(
        self, settings: dict[str, JsonValue], *, offset: int, line: int, builtin: bool
    ) -> dict[str, JsonValue]:
        if offset < 0 or line < 1:
            raise PreviewError("无效的预览位置")
        name = self.display or self.path
        result: dict[str, JsonValue] = {"ref": self.reference(), "path": name}
        if not builtin and not offset and preferred(name, settings) != "preview":
            return {**result, "kind": "external"}
        page = read_position(self.root, self.path, offset=offset, line=line)
        return {
            **result,
            "kind": page.kind,
            "mime": page.mime,
            "data": page.data,
            "line": page.line,
            "offset": page.offset,
            "next_offset": page.next_offset,
            "size": page.size,
            "auto_fallback": not builtin and settings.get("fallback", "ask") != "ask",
        }


def locate(
    source: FileSource,
    attachments: tuple[FileSource, ...],
    recent: tuple[str, ...],
) -> FileSource | list[FileSource]:
    """Never repair explicit paths by guessing a different directory or attachment."""
    root, path = source.root, source.path
    try:
        _, relative = resolve_file(root, path)
    except MissingFile:
        if source.attachment or not path or "/" in path or "\\" in path or ":" in path:
            raise
        found = find_candidates(root, path, recent)
        candidates = [FileSource(root, item) for item in found.paths]
        for ref in attachments:
            if Path(ref.display) != Path(path):
                continue
            try:
                resolve_file(ref.root, ref.path)
            except PreviewError:
                continue
            candidates.append(ref)
        if not candidates:
            if not found.complete:
                raise PreviewError("搜索范围过大, 请使用相对路径") from None
            raise
        if found.complete and len(candidates) == 1:
            return candidates[0]
        return candidates
    return FileSource(root, relative, source.attachment, source.display)


def choices(sources: list[FileSource]) -> dict[str, JsonValue]:
    items: list[JsonValue] = []
    for source in sources:
        item = source.reference()
        if source.attachment:
            item["name"] = f"{source.display} · 附件 {source.attachment[:6]}"
        items.append(item)
    return {"kind": "choices", "choices": items}
