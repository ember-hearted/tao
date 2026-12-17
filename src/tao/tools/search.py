"""Read-only workspace search with nested Git ignore rules."""

import asyncio
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from time import monotonic

import regex
from pathspec import GitIgnoreSpec

from ..ai.types import Tool

MAX_OUTPUT = 50 * 1024
MAX_FILE = 2 * 1024 * 1024
DEFAULTS = {"ls": 500, "find": 1000, "grep": 100}


@contextmanager
def _directory(name, parent=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _read(fd, name):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise PermissionError(name)
        data = file.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise OverflowError(name)
        return data


def _rules(fd, folder, inherited):
    try:
        mode = os.stat(".gitignore", dir_fd=fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return inherited
    if not stat.S_ISREG(mode):
        return inherited
    text = _read(fd, ".gitignore").decode("utf8", "replace")
    return (*inherited, (folder, GitIgnoreSpec.from_lines(text.splitlines())))


def _ignored(path, directory, rules):
    for folder, spec in reversed(rules):
        local = path.relative_to(folder).as_posix() + ("/" if directory else "")
        match = spec.check_file(local)
        if match.include is not None:
            return match.include
    return False


def _search(base, name, args):
    target = Path(args.get("path", "."))
    if target.is_absolute() or ".." in target.parts:
        raise PermissionError("expected a workspace-relative path")
    limit = args.get("limit", DEFAULTS[name])
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1 to 1000")
    pattern = args.get("pattern")
    if name == "grep":
        query = regex.escape(pattern) if args.get("literal") else pattern
        matcher = regex.compile(query, regex.I if args.get("ignore_case") else 0)

    deadline = monotonic() + 10
    items = []
    used = 64
    truncated = False

    def add(**row):
        nonlocal used
        used += len(json.dumps(row, ensure_ascii=False).encode()) + 2
        if len(items) == limit or used > MAX_OUTPUT:
            raise OverflowError
        items.append(row)

    def scan(fd, path):
        nonlocal truncated
        if args.get("glob") and not path.match(args["glob"]):
            return
        try:
            data = _read(fd, path.name)
        except OverflowError:
            truncated = True
            return
        if b"\0" in data:
            return
        try:
            lines = data.decode("utf8").splitlines()
        except UnicodeDecodeError:
            return
        for number, line in enumerate(lines, start=1):
            if monotonic() > deadline:
                raise TimeoutError
            if match := matcher.search(line, timeout=0.1):
                start = max(0, match.start() - 100)
                if len(line) > 500:
                    truncated = True
                else:
                    start = 0
                add(path=str(path), line=number, text=line[start : start + 500])

    def walk(fd, folder, remaining, inherited):
        rules = _rules(fd, folder, inherited)
        names = [remaining[0]] if remaining else sorted(os.listdir(fd))
        for entry in names:
            if monotonic() > deadline:
                raise TimeoutError
            path = folder / entry
            mode = os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode
            directory = stat.S_ISDIR(mode)
            if (
                entry in {".git", ".tao"}
                or not (directory or stat.S_ISREG(mode))
                or _ignored(path, directory, rules)
            ):
                if remaining:
                    raise PermissionError(entry)
                continue
            if remaining and not directory and (len(remaining) > 1 or name != "grep"):
                raise NotADirectoryError(entry)
            if name == "ls" and not remaining:
                add(path=str(path), kind="directory" if directory else "file")
            elif directory:
                with _directory(entry, fd) as child:
                    walk(child, path, remaining[1:], rules)
            elif name == "find" and path.match(pattern):
                add(path=str(path), kind="file")
            elif name == "grep":
                scan(fd, path)

    try:
        with _directory(base) as fd:
            walk(fd, Path("."), target.parts, ())
    except (OverflowError, TimeoutError):
        truncated = True
    return dict(items=items, count=len(items), truncated=truncated)


def search_tools(root) -> list[Tool]:
    base = Path(root).resolve(strict=True)
    string = dict(type="string", minLength=1, maxLength=512)

    def make(name, snippet):
        async def execute(args, update):
            return await asyncio.to_thread(_search, base, name, args)

        props = dict(
            path=string,
            limit=dict(type="integer", minimum=1, maximum=1000, default=DEFAULTS[name]),
        )
        if name != "ls":
            props["pattern"] = string
        if name == "grep":
            props.update(
                glob=string,
                literal=dict(type="boolean"),
                ignore_case=dict(type="boolean"),
            )
        return Tool(
            name=name,
            description=snippet
            + " Paths are workspace-relative. Returns items, count and truncated.",
            prompt_snippet=snippet,
            category="read",
            read_only=True,
            execute=execute,
            parameters=dict(
                type="object",
                properties=props,
                required=[] if name == "ls" else ["pattern"],
                additionalProperties=False,
            ),
        )

    return [
        make("ls", "List one directory, respecting .gitignore."),
        make("find", "Recursively find files by glob pattern, e.g. *.py."),
        make(
            "grep",
            "Search UTF-8 files by regex or literal text, optionally filtered by glob.",
        ),
    ]
