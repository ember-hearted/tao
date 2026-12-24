"""各平台沙箱执行器的 argv 与失败即拒绝行为."""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from agent.session import JsonlBackend
from ai.path import PathContext
from ai.providers.faux import FauxStream
from ai.sandbox import SandboxMode
from app.agents import build_general_agent
from app.main import (
    _print_options,
    _repl_options,
    _serve_options,
    _ShellArgs,
    build_parser,
)
from app.profiles.default import build_profile
from workspace import sandbox as sandbox_module
from workspace.sandbox import (
    SANDBOX_UNAVAILABLE,
    LocalSandbox,
    SandboxUnavailable,
)


def _which(available: dict[str, str]) -> Callable[[str], str | None]:
    return lambda name: available.get(name)


def _sandbox(root: Path, *, mode: SandboxMode = "workspace-write") -> LocalSandbox:
    return LocalSandbox(enabled=True, mode=mode, path=PathContext.from_cwd(str(root)))


def test_linux_bwrap_binds_workspace_and_temp_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    temp = tmp_path / "tmp"
    work.mkdir()
    temp.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", _which({"bwrap": "/usr/bin/bwrap"}))
    monkeypatch.setenv("TMPDIR", str(temp))

    wrapped = _sandbox(work).wrap_argv(["bash", "-c", "true"], cwd=str(work))

    root = str(work.resolve())
    assert wrapped == [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--bind",
        root,
        root,
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--bind",
        str(temp.resolve()),
        str(temp.resolve()),
        "--chdir",
        root,
        "--",
        "bash",
        "-c",
        "true",
    ]


def test_linux_read_only_binds_workspace_and_temp_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    temp = tmp_path / "tmp"
    work.mkdir()
    temp.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", _which({"bwrap": "/usr/bin/bwrap"}))
    monkeypatch.setenv("TMPDIR", str(temp))

    wrapped = _sandbox(work, mode="read-only").wrap_argv(["bash", "-c", "true"], cwd=str(work))

    assert "--bind" not in wrapped
    root = str(work.resolve())
    assert ["--ro-bind", root, root] == wrapped[5:8]
    assert ["--ro-bind", str(temp.resolve()), str(temp.resolve())] == wrapped[12:15]


def test_linux_missing_bwrap_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", _which({}))
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(tmp_path).wrap_argv(["bash", "-c", "true"], cwd=str(tmp_path))
    assert SANDBOX_UNAVAILABLE in str(error.value)
    assert "bwrap" in str(error.value)


def test_macos_uses_seatbelt_profile_with_read_and_scoped_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    temp = tmp_path / "tmp"
    work.mkdir()
    temp.mkdir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", _which({"sandbox-exec": "/usr/bin/sandbox-exec"}))
    monkeypatch.setenv("TMPDIR", str(temp))

    argv = ["bash", "-c", "true"]
    wrapped = _sandbox(work).wrap_argv(argv, cwd=str(work))

    assert wrapped[0] == "/usr/bin/sandbox-exec"
    assert wrapped[1] == "-p"
    assert wrapped[3:] == argv
    profile = wrapped[2]
    root = str(work.resolve()).replace("\\", "\\\\")
    temp_root = str(temp.resolve()).replace("\\", "\\\\")
    assert "(deny default)" in profile
    assert "(allow process-exec*)" in profile
    assert "(allow signal (target same-sandbox))" in profile
    assert "(allow system-socket)" in profile
    assert "(allow file-read*)" in profile
    assert f'(subpath "{root}")' in profile
    assert f'(subpath "{temp_root}")' in profile
    assert '(literal "/dev/null")' in profile


def test_macos_read_only_profile_grants_no_workspace_or_temp_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    temp = tmp_path / "tmp"
    work.mkdir()
    temp.mkdir()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", _which({"sandbox-exec": "/usr/bin/sandbox-exec"}))
    monkeypatch.setenv("TMPDIR", str(temp))

    profile = _sandbox(work, mode="read-only").wrap_argv(["bash", "-c", "true"], cwd=str(work))[2]

    assert "(allow file-read*)" in profile
    assert f'(subpath "{work.resolve()}")' not in profile
    assert f'(subpath "{temp.resolve()}")' not in profile
    assert profile.count("(allow file-write*") == 1
    assert '(literal "/dev/null")' in profile


def test_macos_missing_sandbox_exec_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", _which({}))
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(tmp_path).wrap_argv(["bash", "-c", "true"], cwd=str(tmp_path))
    assert SANDBOX_UNAVAILABLE in str(error.value)
    assert "sandbox-exec" in str(error.value)


def _install_wsl(
    monkeypatch: pytest.MonkeyPatch, *, returncode: int = 0, out: str = ""
) -> list[list[str]]:
    seen: list[list[str]] = []
    monkeypatch.setattr(
        sys,
        "platform",
        "win32",
    )
    monkeypatch.setattr(
        shutil,
        "which",
        _which({"wsl.exe": r"C:\Windows\System32\wsl.exe"}),
    )

    class Probe:
        def __init__(self) -> None:
            self.returncode = returncode

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            del timeout
            return out.encode(), b""

        def kill(self) -> None:
            return None

        def wait(self) -> int:
            return self.returncode

    def fake_spawn(argv: list[str]) -> Probe:
        seen.append(list(argv))
        return Probe()

    monkeypatch.setattr(sandbox_module, "spawn", fake_spawn)
    return seen


def test_windows_wsl_bwrap_runs_bash_in_translated_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install_wsl(monkeypatch, out="/usr/bin/bwrap\n")
    wrapped = _sandbox(Path("C:/unused")).wrap_argv(
        [r"C:\Program Files\Git\bin\bash.exe", "--noprofile", "--norc", "-c", "pwd"],
        cwd=r"C:\work\project",
    )

    assert seen == [[r"C:\Windows\System32\wsl.exe", "-e", "sh", "-c", "command -v bwrap"]]
    assert wrapped == [
        r"C:\Windows\System32\wsl.exe",
        "-e",
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--bind",
        "/mnt/c/work/project",
        "/mnt/c/work/project",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--bind",
        "/tmp",
        "/tmp",
        "--chdir",
        "/mnt/c/work/project",
        "--",
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        "pwd",
    ]


def test_windows_read_only_uses_read_only_binds(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_wsl(monkeypatch, out="/usr/bin/bwrap\n")
    wrapped = _sandbox(Path("C:/unused"), mode="read-only").wrap_argv(
        ["bash.exe", "-c", "true"], cwd=r"D:\work"
    )
    assert "--bind" not in wrapped
    assert wrapped.count("--ro-bind") == 3
    assert "/mnt/d/work" in wrapped


def test_windows_missing_wsl_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", _which({}))
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(tmp_path).wrap_argv(["bash.exe", "-c", "true"], cwd=r"C:\work")
    assert SANDBOX_UNAVAILABLE in str(error.value)
    assert "WSL" in str(error.value)


def test_windows_wsl_without_bwrap_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_wsl(monkeypatch, returncode=1)
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(Path("C:/unused")).wrap_argv(["bash.exe", "-c", "true"], cwd=r"C:\work")
    assert SANDBOX_UNAVAILABLE in str(error.value)
    assert "bwrap" in str(error.value)


def test_windows_unc_path_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_wsl(monkeypatch, out="/usr/bin/bwrap\n")
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(Path("C:/unused")).wrap_argv(
            ["bash.exe", "-c", "true"], cwd=r"\\server\share\work"
        )
    assert "UNC" in str(error.value)


def test_unsupported_platform_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "freebsd")
    with pytest.raises(SandboxUnavailable) as error:
        _sandbox(tmp_path).wrap_argv(["bash", "-c", "true"], cwd=str(tmp_path))
    assert SANDBOX_UNAVAILABLE in str(error.value)
    assert "freebsd" in str(error.value)


def test_read_only_check_denies_writes_and_exec(tmp_path: Path) -> None:
    path = PathContext.from_cwd(str(tmp_path))
    sandbox = LocalSandbox(enabled=True, mode="read-only", path=path)
    assert sandbox.check("read", "read", {"path": "note.txt"}, path) is None
    assert sandbox.check("write", "write", {"path": "note.txt"}, path) is not None
    assert sandbox.check("exec", "bash", {"command": "pwd"}, path) is not None


def test_every_shell_options_factory_carries_the_sandbox_flag() -> None:
    parser = build_parser()

    def parse(*argv: str) -> _ShellArgs:
        args = cast(_ShellArgs, parser.parse_args(argv))
        args.backend = JsonlBackend()
        args.approval = "ask"
        args.approval_locked = False
        args.cwd = "."
        return args

    assert _print_options(parse("print", "--sandbox", "hi")).sandbox is True
    assert _repl_options(parse("run", "--sandbox")).sandbox is True
    assert _serve_options(parse("tui", "--sandbox")).sandbox is True
    assert _serve_options(parse("serve", "--sandbox")).sandbox is True


def test_shared_agent_builder_wires_the_sandbox_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[tuple[bool, str]] = []
    real = sandbox_module.sandbox_from_flag

    def fake(enabled: bool, *, cwd: str, mode: SandboxMode = "workspace-write") -> LocalSandbox:
        captured.append((enabled, cwd))
        return real(enabled, cwd=cwd, mode=mode)

    monkeypatch.setattr(sandbox_module, "sandbox_from_flag", fake)
    agent = build_general_agent(
        profile=build_profile(),
        stream=FauxStream([]),
        provider="faux",
        model="faux-1",
        cwd=str(tmp_path),
        sandbox=True,
    )
    assert captured == [(True, str(tmp_path))]
    asyncio.run(agent.close())
