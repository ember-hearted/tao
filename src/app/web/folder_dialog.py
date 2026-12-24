"""本机系统文件夹选择框.

浏览器的 ``<input type="file" webkitdirectory>`` 只暴露 ``webkitRelativePath``,
拿不到 tao 要的绝对目录. ``tao serve`` 跑在用户机器上, 所以由这个模块打开
操作系统自己的文件夹对话框.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import sys
import textwrap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from ai.process import spawn

_CANCEL_MARKERS = ("user canceled", "user cancelled", "-128")
_UNAVAILABLE_MARKERS = (
    "cannot open display",
    "could not connect to display",
    "unable to init server",
    "no display",
    "no user interaction",
    "not allowed to interact",
    "没有交互式桌面",
    "无法打开文件夹选择框",
)
_MAC_SCRIPT = 'POSIX path of (choose folder with prompt "选择工作区文件夹")'
_WINDOWS_SCRIPT = textwrap.dedent(
    """\
    $ErrorActionPreference = 'Stop'
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
    $owner = $null
    try {
      Add-Type -AssemblyName System.Windows.Forms
      $interactive = [System.Windows.Forms.SystemInformation]::UserInteractive
      if (-not $interactive) {
        [Console]::Error.Write('当前会话没有交互式桌面, 无法打开文件夹选择框')
        exit 2
      }
      $foregroundSource = @'
    using System;
    using System.Runtime.InteropServices;
    public static class TaoFolderForeground {
      [DllImport("user32.dll")]
      public static extern IntPtr GetForegroundWindow();
      [DllImport("user32.dll")]
      public static extern uint GetWindowThreadProcessId(
        IntPtr hWnd, IntPtr lpdwProcessId);
      [DllImport("kernel32.dll")]
      public static extern uint GetCurrentThreadId();
      [DllImport("user32.dll")]
      public static extern bool AttachThreadInput(
        uint idAttach, uint idAttachTo, bool fAttach);
      [DllImport("user32.dll")]
      public static extern bool SetForegroundWindow(IntPtr hWnd);
    }
    '@
      # Add-Type -TypeDefinition 每次启动 PowerShell 都要编译 C#. 置前辅助类型
      # 只编译一次并缓存到用户目录, 之后直接加载, 避免每次选目录都等待编译.
      # 改动上面的 C# 后要抬高版本号, 否则会继续加载旧缓存.
      $foregroundReady = $false
      try {
        $cacheRoot = $env:LOCALAPPDATA
        if (-not $cacheRoot) { $cacheRoot = $env:TEMP }
        $cacheDir = Join-Path (Join-Path $cacheRoot 'tao') 'folder-picker'
        $edition = $PSVersionTable.PSEdition
        if (-not $edition) { $edition = 'Desktop' }
        $version = 'foreground-v1-' + $edition + $PSVersionTable.PSVersion.Major
        $cacheFile = Join-Path $cacheDir ($version + '.dll')
        if (Test-Path -LiteralPath $cacheFile) {
          try {
            Add-Type -LiteralPath $cacheFile
            $foregroundReady = $true
          } catch {
            Remove-Item -LiteralPath $cacheFile -Force -ErrorAction SilentlyContinue
          }
        }
        if (-not $foregroundReady) {
          if (-not (Test-Path -LiteralPath $cacheDir)) {
            New-Item -ItemType Directory -Path $cacheDir -Force | Out-Null
          }
          $tempFile = Join-Path $cacheDir ($version + '-' + $PID + '.dll')
          try {
            Add-Type -TypeDefinition $foregroundSource -OutputAssembly $tempFile -OutputType Library
            if (-not (Test-Path -LiteralPath $cacheFile)) {
              Move-Item -LiteralPath $tempFile -Destination $cacheFile -Force
            }
          } finally {
            Remove-Item -LiteralPath $tempFile -Force -ErrorAction SilentlyContinue
          }
          if (Test-Path -LiteralPath $cacheFile) {
            Add-Type -LiteralPath $cacheFile
            $foregroundReady = $true
          }
        }
      } catch {
        # 缓存不可用时退回内存编译, 不影响对话框.
      }
      if (-not $foregroundReady -and ('TaoFolderForeground' -as [type])) {
        $foregroundReady = $true
      }
      if (-not $foregroundReady) {
        try {
          Add-Type -TypeDefinition $foregroundSource
          $foregroundReady = $true
        } catch {
          # 编译或置前失败时, TopMost 所有者仍把对话框留在浏览器前面.
        }
      }
      $owner = New-Object System.Windows.Forms.Form
      $owner.TopMost = $true
      $owner.ShowInTaskbar = $false
      $owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
      $owner.StartPosition = [System.Windows.Forms.FormStartPosition]::Manual
      $owner.Left = -32000
      $owner.Top = -32000
      $owner.Width = 1
      $owner.Height = 1
      $owner.Show()
      $owner.Activate()
      if ($foregroundReady) {
        try {
          $foreground = [TaoFolderForeground]::GetForegroundWindow()
          $current = [TaoFolderForeground]::GetCurrentThreadId()
          $foreign = [TaoFolderForeground]::GetWindowThreadProcessId(
            $foreground, [IntPtr]::Zero)
          if ($foreign -ne 0 -and $foreign -ne $current) {
            [void][TaoFolderForeground]::AttachThreadInput($current, $foreign, $true)
            [void][TaoFolderForeground]::SetForegroundWindow($owner.Handle)
            [void][TaoFolderForeground]::AttachThreadInput($current, $foreign, $false)
          } else {
            [void][TaoFolderForeground]::SetForegroundWindow($owner.Handle)
          }
        } catch {
          # 置前失败时, TopMost 所有者仍把对话框留在浏览器前面.
        }
      }
      $dialog = New-Object System.Windows.Forms.FolderBrowserDialog
      $dialog.Description = '选择工作区文件夹'
      $dialog.ShowNewFolderButton = $true
      try { $dialog.UseDescriptionForTitle = $true } catch { }
      $start = [Environment]::GetFolderPath('UserProfile')
      if ($start) { $dialog.SelectedPath = $start }
      $chosen = $dialog.ShowDialog($owner)
      $ok = [System.Windows.Forms.DialogResult]::OK
      if ($chosen -eq $ok -and $dialog.SelectedPath) {
        [Console]::Out.Write($dialog.SelectedPath)
        exit 0
      }
      exit 1
    } catch {
      if ($_.Exception) { [Console]::Error.Write($_.Exception.Message) }
      exit 2
    } finally {
      if ($null -ne $owner) { $owner.Dispose() }
    }
    """
)


class FolderDialogError(RuntimeError):
    """当前环境打不开系统文件夹选择框."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class FolderPick:
    cancelled: bool
    path: str | None


Runner = Callable[[Sequence[str]], CommandResult]
Which = Callable[[str], str | None]
TkPicker = Callable[[], str | None]
_Kind = Literal["ok", "cancel", "unavailable"]


def pick_folder(
    *,
    system: str | None = None,
    environ: Mapping[str, str] | None = None,
    runner: Runner | None = None,
    which: Which | None = None,
    tk_picker: TkPicker | None = None,
) -> FolderPick:
    """打开系统文件夹选择框. 用户取消时 ``cancelled`` 为真, 路径为空."""
    platform = sys.platform if system is None else system
    env = os.environ if environ is None else environ
    run = _default_runner if runner is None else runner
    find = _which if which is None else which
    choose = _tk_pick if tk_picker is None else tk_picker
    if platform == "win32":
        return _pick_windows(run, find, choose)
    if platform == "darwin":
        return _pick_darwin(run, find)
    return _pick_linux(run, find, choose, env)


def _which(name: str) -> str | None:
    return shutil.which(name)


def _default_runner(argv: Sequence[str]) -> CommandResult:
    try:
        with spawn(argv) as process:
            stdout, stderr = process.communicate()
    except FileNotFoundError as error:
        raise FolderDialogError(f"找不到文件夹选择程序: {argv[0]}") from error
    except OSError as error:
        raise FolderDialogError(f"无法启动文件夹选择框: {error}") from error
    return CommandResult(
        process.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    )


def _windows_argv(executable: str) -> list[str]:
    encoded = base64.b64encode(_WINDOWS_SCRIPT.encode("utf-16-le")).decode("ascii")
    return [
        executable,
        "-NoProfile",
        "-STA",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        encoded,
    ]


def _has_display(environ: Mapping[str, str]) -> bool:
    return bool(environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"))


def _clean_path(raw: str) -> str:
    text = raw.replace("\x00", "").strip()
    if not text:
        return ""
    line = text.splitlines()[0].strip()
    if line in {"/", "\\"}:
        return line
    if len(line) == 3 and line[1] == ":" and line[2] in "\\/":
        return line[0] + ":\\"
    return line.rstrip("\\/")


def _classify(result: CommandResult) -> _Kind:
    if result.returncode == 0:
        return "ok"
    blob = f"{result.stdout}\n{result.stderr}".lower()
    if any(marker in blob for marker in _CANCEL_MARKERS):
        return "cancel"
    if any(marker in blob for marker in _UNAVAILABLE_MARKERS):
        return "unavailable"
    if "execution error" in blob:
        return "unavailable"
    if result.returncode == 1:
        return "cancel"
    return "unavailable"


def _from_command(result: CommandResult) -> FolderPick | None:
    kind = _classify(result)
    if kind == "unavailable":
        return None
    if kind == "cancel":
        return FolderPick(cancelled=True, path=None)
    path = _clean_path(result.stdout)
    if not path:
        return FolderPick(cancelled=True, path=None)
    return FolderPick(cancelled=False, path=path)


def _from_tk(choose: TkPicker) -> FolderPick:
    path = _clean_path(choose() or "")
    if not path:
        return FolderPick(cancelled=True, path=None)
    return FolderPick(cancelled=False, path=path)


def _unavailable(detail: str) -> FolderDialogError:
    return FolderDialogError(f"无法打开系统文件夹选择框: {detail}. 请直接输入目录绝对路径。")


def _fallback_tk(choose: TkPicker, earlier: str) -> FolderPick:
    try:
        return _from_tk(choose)
    except FolderDialogError as error:
        raise _unavailable(f"{earlier}; {error}") from error


def _pick_windows(run: Runner, find: Which, choose: TkPicker) -> FolderPick:
    earlier = "找不到 powershell.exe"
    executable = find("powershell.exe") or find("powershell")
    if executable:
        try:
            result = run(_windows_argv(executable))
        except FolderDialogError as error:
            earlier = str(error)
        else:
            chosen = _from_command(result)
            if chosen is not None:
                return chosen
            earlier = result.stderr.strip() or f"退出码 {result.returncode}"
    return _fallback_tk(choose, earlier)


def _pick_darwin(run: Runner, find: Which) -> FolderPick:
    executable = find("osascript")
    if not executable:
        raise _unavailable("找不到 osascript")
    try:
        result = run([executable, "-e", _MAC_SCRIPT])
    except FolderDialogError as error:
        raise _unavailable(str(error)) from error
    chosen = _from_command(result)
    if chosen is not None:
        return chosen
    detail = result.stderr.strip() or f"退出码 {result.returncode}"
    raise _unavailable(detail)


def _linux_commands(home: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    start = home or "."
    return (
        ("zenity", ("--file-selection", "--directory", "--title=选择工作区文件夹")),
        ("kdialog", ("--getexistingdirectory", start, "--title", "选择工作区文件夹")),
    )


def _pick_linux(
    run: Runner,
    find: Which,
    choose: TkPicker,
    environ: Mapping[str, str],
) -> FolderPick:
    if not _has_display(environ):
        raise _unavailable("当前环境没有图形界面, 未设置 DISPLAY 或 WAYLAND_DISPLAY")
    errors: list[str] = []
    for name, args in _linux_commands(environ.get("HOME", "")):
        executable = find(name)
        if not executable:
            continue
        try:
            result = run([executable, *args])
        except FolderDialogError as error:
            errors.append(str(error))
            continue
        chosen = _from_command(result)
        if chosen is not None:
            return chosen
        errors.append(name + ": " + (result.stderr.strip() or f"退出码 {result.returncode}"))
    try:
        return _from_tk(choose)
    except FolderDialogError as error:
        errors.append(str(error))
    detail = "; ".join(errors) if errors else "没有 zenity、kdialog 或 tkinter"
    raise _unavailable(detail)


def _tk_pick() -> str | None:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as error:
        raise FolderDialogError("当前 Python 没有 tkinter, 无法打开文件夹选择框") from error
    widgets = cast("Any", tk)
    dialogs = cast("Any", filedialog)
    tcl_error = cast("type[BaseException]", widgets.TclError)
    try:
        root = widgets.Tk()
    except tcl_error as error:
        raise FolderDialogError("无法打开系统文件夹选择框: 没有可用的图形会话") from error
    try:
        root.withdraw()
        with contextlib.suppress(tcl_error):
            root.attributes("-topmost", True)
        root.update()
        chosen = dialogs.askdirectory(parent=root, title="选择工作区文件夹", mustexist=True)
    finally:
        root.destroy()
    if not isinstance(chosen, str) or not chosen.strip():
        return None
    return chosen
