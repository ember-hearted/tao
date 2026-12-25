"""发布版本校验与预演.

只接受 PEP 440 的 X.Y.Z、X.Y.ZrcN、X.Y.ZaN. 标签为 v<version>.
aN 与 rcN 的 GitHub Release 必须带 --prerelease.

跑法:

    uv run python scripts/release.py --check
    uv run python scripts/release.py --dry-run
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


@dataclass(frozen=True, slots=True)
class Release:
    version: str
    tag: str
    prerelease: bool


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


def resolve_release(version: str | None, pyproject: Path) -> Release:
    """版本缺省取 pyproject.toml; 显式给出时必须与之一致."""
    project_version = read_project_version(pyproject)
    chosen = project_version if version is None else version
    release = parse_version(chosen)
    if chosen != project_version:
        raise ReleaseError(f"版本 {chosen!r} 与 {pyproject} 的 {project_version!r} 不一致")
    return release


def release_commands(release: Release) -> tuple[str, str]:
    """返回将要执行的 git tag 与 gh release create 命令."""
    tag_cmd = f"git tag {release.tag}"
    release_cmd = f"gh release create {release.tag}"
    if release.prerelease:
        release_cmd += " --prerelease"
    return tag_cmd, release_cmd


def format_check(release: Release) -> str:
    flag = "true" if release.prerelease else "false"
    return f"version: {release.version}\ntag: {release.tag}\nprerelease: {flag}"


def format_dry_run(release: Release) -> str:
    tag_cmd, release_cmd = release_commands(release)
    return f"{format_check(release)}\n{tag_cmd}\n{release_cmd}"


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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        release = resolve_release(args.version, args.pyproject)
    except ReleaseError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.dry_run:
        print(format_dry_run(release))
        return 0
    print(format_check(release))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
