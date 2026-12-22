"""真实启动脚本, Windows 上检测子进程是否有可见的控制台窗口."""

import asyncio
import os
import sys
from pathlib import Path

from ai.process import spawn

_CHECK_CONSOLE = """
import sys
if sys.platform == 'win32':
    import ctypes
    console = ctypes.windll.kernel32.GetConsoleWindow
    console.restype = ctypes.c_void_p
    visible = ctypes.windll.user32.IsWindowVisible
    visible.argtypes = [ctypes.c_void_p]
    if visible(console()):
        raise RuntimeError("visible console")
print('ok')
"""


def test_repeated_python_tools_have_no_visible_console(tmp_path: Path) -> None:
    args = [sys.executable, "-c", _CHECK_CONSOLE]
    log = tmp_path / "python.log"

    async def run_command() -> None:
        async with spawn(args, cwd=str(tmp_path), env=dict(os.environ), log=log, grace=2) as poll:
            async with asyncio.timeout(10):
                while poll() is None:
                    await asyncio.sleep(0.01)
            assert poll() == 0, log.read_bytes()
        assert log.read_bytes().strip() == b"ok"

    for _ in range(5):
        with spawn(args) as process:
            stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, stderr
        assert stdout.strip() == b"ok"
        asyncio.run(run_command())
