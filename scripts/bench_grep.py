"""Run `uv run python scripts/bench_grep.py` before and after on the same checkout.

Keep temp/grep64 between runs. Each case uses identical paths, sizes and regex.
Use --fresh for default-timeout first-open trials, --fresh --profile for a
separate worker trace without the deadline. Concurrent read times overlap.
"""

import argparse
import asyncio
import cProfile
import json
import platform
import pstats
from collections.abc import Callable
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

from agent.jobs import JobManager
from ai.message import JsonValue, TextContent
from ai.tool import ToolContext, ToolResult
from workspace.tools.grep import GrepTool

ROOT = Path("temp/grep64").resolve()
PATTERN = r"[sS]lash.{0,70}(images|attachments)|(images|attachments).{0,70}[sS]lash"
COUNT = 2470
SIZE = 9300


class Signal:
    aborted = False

    def add_listener(self, listener: Callable[[], None]) -> None:
        pass


def fixture(tree: Path, hits: int) -> None:
    def ensure(path: Path, data: bytes) -> None:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        elif path.read_bytes() != data:
            raise ValueError(f"Unexpected fixture content: {path}")

    ensure(tree / ".gitignore", b"node_modules/\ndist/\n*.generated.ts\n")
    body = b"export const status = resolveItem(source.items, options);\n" * 170
    for i in range(COUNT):
        package = tree / "packages" / f"pkg{i // 65:02}"
        if i % 65 == 0:
            ensure(package / ".gitignore", b"*.tmp.ts\n!keep.tmp.ts\n")
            for name in ("dist/out.ts", "skip.tmp.ts", "other.js"):
                ensure(package / name, b"slash images\n")
        prefix = b"// slash images\n" if i < hits else b"// other images\n"
        path = package / "src" / f"module{i // 5:04}" / f"file{i:04}.ts"
        ensure(path, (prefix + body)[:SIZE])


def check(result: ToolResult, hits: int) -> None:
    text = "".join(x.text for x in result.content if isinstance(x, TextContent))
    info = result.structured_content
    if result.is_error or not isinstance(info, dict) or info["matches"] != min(hits, 25):
        raise AssertionError(text)
    if text.count(":1: // slash images") != min(hits, 25) or ("limit reached" in text) != (
        hits > 25
    ):
        raise AssertionError(text)


def profile(args: dict[str, JsonValue], ctx: ToolContext, hits: int) -> dict[str, object]:
    reads: list[tuple[int, float]] = []
    read = Path.read_bytes

    def measured(path: Path) -> bytes:
        start = perf_counter()
        data = read(path)
        reads.append((len(data), perf_counter() - start))
        return data

    with patch.object(Path, "read_bytes", measured), cProfile.Profile() as profiler:
        result = GrepTool()._grep(args, ctx)
    check(result, hits)
    stats = pstats.Stats(profiler).get_stats_profile()
    report: dict[str, object] = {
        "read_files": len(reads),
        "bytes": sum(n for n, _ in reads),
        "sum_read_ms": round(1000 * sum(t for _, t in reads), 2),
        "profile_seconds": stats.total_tt,
    }
    for name, stat in stats.func_profiles.items():
        if (
            name in {"iter_files", "_split_lines", "relative_display_path", "is_ignored"}
            or "'search' of 're.Pattern'" in name
        ):
            report[name] = {"calls": stat.ncalls, "ms": round(stat.cumtime * 1000, 2)}
    return report


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Create new trees for first-open measurements; never reuse existing trees",
    )
    parser.add_argument(
        "--profile", action="store_true", help="Only run diagnostic worker profiles"
    )
    options = parser.parse_args()
    print(platform.platform(), platform.python_version(), flush=True)
    cwd = ROOT / "workspace"
    cwd.mkdir(parents=True, exist_ok=True)
    updates: list[ToolResult] = []
    ctx = ToolContext(cwd=str(cwd), signal=Signal(), on_update=updates.append)
    manager = JobManager()
    for case, hits in (("none", 0), ("rare", 2), ("limit", 30)):
        tree = ROOT / case
        if options.fresh:
            tree = ROOT / f"fresh-{case}-{perf_counter():.6f}"
            tree.mkdir()
        fixture(tree, hits)
        args: dict[str, JsonValue] = {
            "pattern": PATTERN,
            "glob": "*.ts",
            "limit": 25,
            "path": str(tree),
        }
        samples: list[float] = []
        if options.profile:
            print(case, json.dumps(profile(args, ctx, hits)), flush=True)
            continue
        for _ in range(1 if options.fresh else 6):
            updates.clear()
            start = perf_counter()
            try:
                result = await manager.execute(GrepTool(), case, args, ctx)
            except TimeoutError:
                print(case, "timeout_ms", round(1000 * (perf_counter() - start)), flush=True)
                if options.fresh:
                    break
                raise
            samples.append(round(1000 * (perf_counter() - start), 3))
            check(result, hits)
        if options.fresh:
            print(case, "first_ms", samples, "updates", len(updates), flush=True)
        else:
            print(
                json.dumps(
                    {
                        "case": case,
                        "warmup_ms": samples[0],
                        "ms": samples[1:],
                        "median_ms": median(samples[1:]),
                        "profile": profile(args, ctx, hits),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
