import os
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .reader import PreviewError, _check_parts, read_position, resolve_file

__all__ = ["Candidates", "find_candidates", "read_position"]

_MAX_ENTRIES = 20_000
_MAX_DIRECTORIES = 2_000
_MAX_RESULTS = 32
_MAX_RECENT = 256


def _missing(root: Path, name: str) -> bool:
    if not name or len(name) > 4096 or name == "." or "/" in name or "\\" in name or "\0" in name:
        return False
    try:
        _check_parts(Path(name))
        (root / name).lstat()
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return False


@dataclass(frozen=True, slots=True)
class Candidates:
    paths: list[str]
    complete: bool = True


def find_candidates(root: Path, name: str, recent: tuple[str, ...] = ()) -> Candidates:
    """Only trust a singleton when the search covered the entire workspace."""
    if not _missing(root, name):
        return Candidates([])
    basename = os.path.normcase(name)
    matches: dict[Path, str] = {}
    for path in recent[:_MAX_RECENT]:
        if len(path) > 4096 or os.path.normcase(Path(path.replace("\\", "/")).name) != basename:
            continue
        try:
            target, relative = resolve_file(root, path)
        except PreviewError:
            continue
        if os.path.normcase(target.name) == basename:
            matches.setdefault(target, relative)
            if len(matches) >= _MAX_RESULTS:
                return Candidates(list(matches.values()), complete=False)
    preferred = list(matches.values())
    pending = deque([root])
    remaining = _MAX_ENTRIES
    directories = 1
    complete = True
    while pending and remaining and len(matches) < _MAX_RESULTS:
        folder = pending.popleft()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not remaining:
                        complete = False
                        break
                    remaining -= 1
                    if "\\" in entry.name or entry.is_symlink() or entry.is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        try:
                            _check_parts(Path(entry.name))
                        except PreviewError:
                            continue
                        if directories >= _MAX_DIRECTORIES:
                            complete = False
                            continue
                        pending.append(Path(entry.path))
                        directories += 1
                    elif os.path.normcase(entry.name) == basename and entry.is_file(
                        follow_symlinks=False
                    ):
                        path = Path(entry.path).relative_to(root).as_posix()
                        try:
                            target, relative = resolve_file(root, path)
                        except PreviewError:
                            complete = False
                            continue
                        matches.setdefault(target, relative)
                        if len(matches) >= _MAX_RESULTS:
                            break
        except OSError:
            complete = False
    others = sorted(set(matches.values()).difference(preferred))
    return Candidates(preferred + others, complete and not pending and len(matches) < _MAX_RESULTS)
