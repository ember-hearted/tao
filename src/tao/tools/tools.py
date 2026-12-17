import asyncio
import os
from pathlib import Path

from ..ai.types import Tool


def workspace(root):
    base = Path(root).resolve(strict=True)

    def path(args):
        target = (base / args["path"]).resolve()
        if not target.is_relative_to(base) or target == base:
            raise PermissionError
        return target

    async def read(args, update):
        with path(args).open(encoding="utf8") as f:
            return "\n".join(f.read(51200).splitlines()[:2000])

    async def write(args, update):
        target = path(args)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args["content"], encoding="utf8")
        return "saved"

    async def edit(args, update):
        target = path(args)
        old = target.read_text(encoding="utf8")
        if not args["old"] or old.count(args["old"]) != 1:
            raise ValueError("expected one match")
        target.write_text(old.replace(args["old"], args["new"]), encoding="utf8")
        return "edited"

    def make(fn, *keys):
        return Tool(
            name=fn.__name__,
            description=fn.__name__ + " UTF-8 file under the workspace",
            parameters=dict(
                type="object",
                properties={k: dict(type="string") for k in keys},
                required=list(keys),
                additionalProperties=False,
            ),
            execute=fn,
            read_only=fn is read,
        )

    return [
        make(read, "path"),
        make(write, "path", "content"),
        make(edit, "path", "old", "new"),
    ]


def shell(root="."):
    async def bash(args, update):
        import signal

        p = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            args["command"],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=root,
            env={"PATH": os.defpath},
            start_new_session=True,
        )
        tail = b""
        try:
            async with asyncio.timeout(60):
                while chunk := await p.stdout.read(4096):
                    tail = (tail + chunk)[-51200:]
                    await update(chunk.decode(errors="replace"))
                return dict(
                    exit_code=await p.wait(), output=tail.decode(errors="replace")
                )
        finally:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await p.wait()

    return Tool(
        name="bash",
        category="exec",
        description="Execute a local shell command",
        read_only=False,
        execute=bash,
        parameters=dict(
            type="object",
            properties=dict(command=dict(type="string")),
            required=["command"],
            additionalProperties=False,
        ),
    )
