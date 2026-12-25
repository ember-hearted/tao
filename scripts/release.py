"""发布版本校验与预演.

只接受 PEP 440 的 X.Y.Z、X.Y.ZrcN、X.Y.ZaN. 标签为 v<version>.
aN 与 rcN 的 GitHub Release 必须带 --prerelease.
发布说明用双语 Markdown, 用 --notes-file 校验, --init-notes 生成模板.

跑法:

    uv run python scripts/release.py --check
    uv run python scripts/release.py --dry-run
    uv run python scripts/release.py --notes-file notes.md
    uv run python scripts/release.py --dry-run --notes-file notes.md
    uv run python scripts/release.py --init-notes notes.md
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PYPROJECT = REPO_ROOT / "pyproject.toml"

_VERSION = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:(?P<pre>a|rc)(?P<serial>0|[1-9]\d*))?$"
)
_PROJECT_HEADER = re.compile(r"(?m)^\[project\]\s*$")
_NEXT_TABLE = re.compile(r"(?m)^\[")
_VERSION_ASSIGN = re.compile(r'(?m)^version\s*=\s*"([^"]+)"\s*$')
_PR_REFERENCE = re.compile(r"(?<!#)#\d+")
_ORDERED_ITEM = re.compile(r"^\d+[.)]\s")

_LANGUAGE_TITLES: tuple[str, ...] = ("中文", "English")
_PLACEHOLDERS: tuple[str, ...] = (
    "TODO",
    "TBD",
    "FIXME",
    "#<",
    "#PR",
    "<!--",
    "{{",
    "}}",
    "待填写",
    "待补充",
    "请填写",
    "在此填写",
)

NOTES_TEMPLATE: str = """## 中文

### TODO

- TODO #<n>

## English

### TODO

- TODO #<n>
"""


@dataclass(frozen=True, slots=True)
class Release:
    version: str
    tag: str
    prerelease: bool


@dataclass(frozen=True, slots=True)
class NotesSummary:
    languages: int
    subsections: int
    bullets: int


@dataclass(slots=True)
class _Section:
    language: str
    start: int
    end: int


class ReleaseError(ValueError):
    """版本不符合发布策略, 或与 pyproject.toml 不一致."""


def parse_version(version: str) -> Release:
    """校验版本字符串并派生标签与预发布标记."""
    match = _VERSION.fullmatch(version)
    if match is None:
        raise ReleaseError(f"版本 {version!r} 不符合发布策略: 只接受 X.Y.Z、X.Y.ZrcN、X.Y.ZaN")
    return Release(
        version=version,
        tag=f"v{version}",
        prerelease=match.group("pre") is not None,
    )


def read_project_version(pyproject: Path) -> str:
    """读取 pyproject.toml 的 project.version."""
    try:
        text = pyproject.read_text(encoding="utf-8")
        tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseError(f"读不了 {pyproject}: {exc}") from exc
    header = _PROJECT_HEADER.search(text)
    if header is None:
        raise ReleaseError(f"{pyproject} 缺少 [project]")
    rest = text[header.end() :]
    nxt = _NEXT_TABLE.search(rest)
    section = rest if nxt is None else rest[: nxt.start()]
    match = _VERSION_ASSIGN.search(section)
    if match is None:
        raise ReleaseError(f"{pyproject} 缺少 project.version")
    return match.group(1)


def render_notes_template() -> str:
    """返回发布说明模板; 占位符未替换前无法通过校验."""
    return NOTES_TEMPLATE


def read_notes_file(path: Path) -> str:
    """读取发布说明文件, 失败时转成 ReleaseError."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseError(f"读不了 {path}: {exc}") from exc


def _heading_title(stripped: str) -> str | None:
    """识别二级标题并返回标题文字; 不是二级标题时返回 None."""
    if stripped == "##":
        return ""
    if stripped.startswith("## "):
        return stripped[3:].strip()
    return None


def _split_sections(lines: list[str], errors: list[str]) -> list[_Section]:
    """按二级标题切出语言区."""
    sections: list[_Section] = []
    current: _Section | None = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        title = _heading_title(stripped)
        if title is None:
            continue
        if current is not None:
            current.end = index
            sections.append(current)
            current = None
        if title not in _LANGUAGE_TITLES:
            errors.append(f"第 {index + 1} 行: 未知的二级标题 {stripped!r}")
            continue
        current = _Section(language=title, start=index + 1, end=len(lines))
    if current is not None:
        sections.append(current)
    return sections


def _validate_section_order(sections: list[_Section], errors: list[str]) -> None:
    """检查语言标题缺失、重复与顺序."""
    counts = {language: 0 for language in _LANGUAGE_TITLES}
    first: dict[str, int] = {}
    for section in sections:
        counts[section.language] += 1
        first.setdefault(section.language, section.start - 1)
    for language in _LANGUAGE_TITLES:
        if counts[language] == 0:
            errors.append(f'缺少 "## {language}" 标题')
        elif counts[language] > 1:
            errors.append(f'重复的 "## {language}" 标题: 出现 {counts[language]} 次')
    if all(counts[language] for language in _LANGUAGE_TITLES) and first["中文"] > first["English"]:
        errors.append('"## 中文" 必须出现在 "## English" 之前')


def _validate_section(section: _Section, lines: list[str], errors: list[str]) -> tuple[int, int]:
    """检查一个语言区, 返回 (小节数, 列表项数)."""
    language = section.language
    current_title: str | None = None
    current_line = 0
    current_bullets = 0
    subsection_count = 0
    bullet_count = 0
    for index in range(section.start, section.end):
        stripped = lines[index].strip()
        if not stripped or stripped == "---":
            continue
        if stripped == "###" or stripped.startswith("### "):
            if current_title is not None and current_bullets == 0:
                errors.append(
                    f"{language} 第 {current_line + 1} 行: "
                    f'小节 {current_title!r} 至少需要一个 "- " 列表项'
                )
            title = "" if stripped == "###" else stripped[4:].strip()
            current_title = title
            current_line = index
            current_bullets = 0
            subsection_count += 1
            if not title:
                errors.append(f"{language} 第 {index + 1} 行: 小节标题为空")
            continue
        if stripped.startswith("- "):
            if current_title is None:
                errors.append(
                    f'{language} 第 {index + 1} 行: "- " 列表项必须位于 "### " 小节内: {stripped!r}'
                )
                continue
            current_bullets += 1
            bullet_count += 1
            if _PR_REFERENCE.search(stripped) is None:
                errors.append(
                    f'{language} 第 {index + 1} 行: 列表项缺少 "#<数字>" PR 引用: {stripped!r}'
                )
            continue
        if stripped.startswith(("* ", "+ ")):
            errors.append(f'{language} 第 {index + 1} 行: 只允许 "- " 列表项: {stripped!r}')
            continue
        if _ORDERED_ITEM.match(stripped):
            errors.append(
                f'{language} 第 {index + 1} 行: 不接受有序列表, 只允许 "- " 列表项: {stripped!r}'
            )
            continue
        errors.append(
            f'{language} 第 {index + 1} 行: 语言区只允许 "### " 小节和 "- " 列表项: {stripped!r}'
        )
    if current_title is not None and current_bullets == 0:
        errors.append(
            f'{language} 第 {current_line + 1} 行: 小节 {current_title!r} 至少需要一个 "- " 列表项'
        )
    if subsection_count == 0:
        errors.append(f'{language} 至少需要一个 "### " 小节')
    return subsection_count, bullet_count


def validate_notes(text: str) -> NotesSummary:
    """校验双语发布说明, 汇总所有错误后返回计数."""
    lines = text.splitlines()
    errors: list[str] = []
    for index, line in enumerate(lines):
        found = [marker for marker in _PLACEHOLDERS if marker in line]
        if found:
            errors.append(f"第 {index + 1} 行: 含未填占位符 {'/'.join(found)}: {line.strip()!r}")
    sections = _split_sections(lines, errors)
    _validate_section_order(sections, errors)
    subsection_count = 0
    bullet_count = 0
    for section in sections:
        subsections, bullets = _validate_section(section, lines, errors)
        subsection_count += subsections
        bullet_count += bullets
    if errors:
        raise ReleaseError("\n".join(errors))
    return NotesSummary(
        languages=len(sections),
        subsections=subsection_count,
        bullets=bullet_count,
    )


def _format_notes_summary(summary: NotesSummary) -> str:
    return (
        f"notes: OK languages: {summary.languages} "
        f"subsections: {summary.subsections} bullets: {summary.bullets}"
    )


def resolve_release(version: str | None, pyproject: Path) -> Release:
    """版本缺省取 pyproject.toml; 显式给出时必须与之一致."""
    project_version = read_project_version(pyproject)
    chosen = project_version if version is None else version
    release = parse_version(chosen)
    if chosen != project_version:
        raise ReleaseError(f"版本 {chosen!r} 与 {pyproject} 的 {project_version!r} 不一致")
    return release


def release_commands(release: Release, notes_file: Path | None = None) -> tuple[str, str]:
    """返回将要执行的 git tag 与 gh release create 命令."""
    tag_cmd = f"git tag {release.tag}"
    release_cmd = f"gh release create {release.tag}"
    if release.prerelease:
        release_cmd += " --prerelease"
    if notes_file is not None:
        release_cmd += f" --notes-file {notes_file}"
    return tag_cmd, release_cmd


def format_check(release: Release) -> str:
    flag = "true" if release.prerelease else "false"
    return f"version: {release.version}\ntag: {release.tag}\nprerelease: {flag}"


def format_dry_run(
    release: Release,
    notes_file: Path | None = None,
    notes_summary: NotesSummary | None = None,
) -> str:
    tag_cmd, release_cmd = release_commands(release, notes_file)
    lines = [format_check(release)]
    if notes_summary is not None:
        lines.append(_format_notes_summary(notes_summary))
    lines.extend((tag_cmd, release_cmd))
    return "\n".join(lines)


def _write_notes_template(path: Path) -> str:
    if path.exists():
        raise ReleaseError(f"笔记文件已存在, 拒绝覆盖: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            handle.write(NOTES_TEMPLATE)
    except FileExistsError as exc:
        raise ReleaseError(f"笔记文件已存在, 拒绝覆盖: {path}") from exc
    except OSError as exc:
        raise ReleaseError(f"写不了 {path}: {exc}") from exc
    return str(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release.py", description="校验发布版本并预演打标签")
    parser.add_argument("version", nargs="?", default=None, help="缺省读取 pyproject.toml")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        help="pyproject.toml 路径",
    )
    parser.add_argument("--check", action="store_true", help="校验版本与 pyproject.toml")
    parser.add_argument("--dry-run", action="store_true", help="打印 git tag 与 gh release create")
    parser.add_argument(
        "--init-notes",
        nargs="?",
        const="-",
        default=None,
        metavar="FILE",
        help="打印发布说明模板; 给出 FILE 时写入该路径",
    )
    parser.add_argument(
        "--notes-file",
        type=Path,
        default=None,
        metavar="FILE",
        help="校验发布说明文件",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.init_notes is not None:
        if args.init_notes == "-":
            sys.stdout.write(render_notes_template())
            return 0
        try:
            created = _write_notes_template(Path(args.init_notes))
        except ReleaseError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(created)
        return 0
    try:
        release = resolve_release(args.version, args.pyproject)
    except ReleaseError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    notes_summary: NotesSummary | None = None
    if args.notes_file is not None:
        try:
            notes_summary = validate_notes(read_notes_file(args.notes_file))
        except ReleaseError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    if args.dry_run:
        print(
            format_dry_run(
                release,
                notes_file=args.notes_file,
                notes_summary=notes_summary,
            )
        )
        return 0
    print(format_check(release))
    if notes_summary is not None:
        print(_format_notes_summary(notes_summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
