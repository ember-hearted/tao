"""TUI 本机文件选择与剪贴板图片读取。"""

import base64
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from shutil import which
from subprocess import TimeoutExpired
from sys import platform
from typing import IO

from ai.process import spawn, tool_environment
from workspace.tools.read import MAX_IMAGE_BYTES

from .client import Row
from .web.inputs import MAX_FILE_BYTES, MAX_FILES, MAX_IMAGES

_FORMATS = ("image/png", "image/jpeg", "image/gif", "image/webp")
_UNSUPPORTED = "图片格式无效, 仅支持 PNG、JPEG、GIF 和 WebP"
_MAC_PICK = """on run argv
    try
        return POSIX path of (choose file default location (POSIX file (item 1 of argv)))
    on error number -128
        return ""
    end try
end run"""
_MAC_IMAGE = """ObjC.import('AppKit');
const pb = $.NSPasteboard.generalPasteboard;
if (pb.canReadObjectForClassesOptions($([$.NSImage]), $({}))) {
    const image = $.NSImage.alloc.initWithPasteboard(pb);
    const bitmap = $.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation);
    const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
    $.NSFileHandle.fileHandleWithStandardOutput.writeData(png);
}
void 0;"""
_PS = """$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
if (![Environment]::UserInteractive) { exit 2 }
"""
_WIN_PICK = """$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.InitialDirectory = $env:TAO_PICK_DIR
if ($dialog.ShowDialog() -eq 'OK') {
    $bytes = [Text.Encoding]::UTF8.GetBytes($dialog.FileName)
    [Console]::OpenStandardOutput().Write($bytes, 0, $bytes.Length)
}"""
_WIN_IMAGE = """$image = [Windows.Forms.Clipboard]::GetImage()
if ($null -ne $image) {
    $stream = New-Object IO.MemoryStream
    $image.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
    $stream.WriteTo([Console]::OpenStandardOutput())
}"""


def _powershell(script: str) -> list[str]:
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _PS + script]


def _desktop() -> None:
    if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        raise ValueError("未检测到图形桌面, 请在本机桌面运行或手动输入文件路径")


def _read_pipe(stream: IO[bytes], limit: int) -> bytes:
    # spawn 的管道无缓冲, 一次 read 可能只返回部分数据。
    data = bytearray()
    while chunk := stream.read(65536):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError("图片超过 5MB 上限" if limit == MAX_IMAGE_BYTES else "系统输出过长")
    return bytes(data)


def _run(argv: list[str], *, cwd: Path | None = None, listing: bool = False) -> bytes:
    action = "打开文件选择器" if cwd is not None else "读取剪贴板"
    env = tool_environment()
    if cwd is not None:
        env["TAO_PICK_DIR"] = str(cwd)
    try:
        proc = spawn(argv, env=env)
        assert proc.stdout and proc.stderr and proc.stdin
        proc.stdin.close()
        with proc.stdout, proc.stderr, ThreadPoolExecutor(max_workers=2) as pool:
            limit = 131072 if listing or cwd is not None else MAX_IMAGE_BYTES
            output = pool.submit(_read_pipe, proc.stdout, limit)
            errors = pool.submit(_read_pipe, proc.stderr, 65536)
            try:
                timeout = 300 if cwd is not None else 10
                data = output.result(timeout)
                error = errors.result(timeout).lower()
                status = proc.wait(timeout=timeout)
            except BaseException:
                proc.kill()
                proc.wait()
                raise
    except (TimeoutError, TimeoutExpired) as exc:
        raise ValueError(f"{action}超时, 请重试") from exc
    except OSError as exc:
        raise ValueError(f"{action}失败, 请检查 {argv[0]} 是否可用") from exc
    if status == 0:
        return data
    if listing and (b"nothing is copied" in error or b"target targets not available" in error):
        return b""
    if status == 1 and Path(argv[0]).name in ("zenity", "kdialog") and not error:
        return b""
    raise ValueError(f"{action}失败, 请检查图形桌面和访问权限")


def pick_file(cwd: Path) -> Path | None:
    """从 cwd 开始选择单个文件, 取消返回 None。不读取文件内容。"""
    cwd = cwd.absolute()
    if platform == "darwin":
        argv = ["osascript", "-e", _MAC_PICK, str(cwd)]
    elif platform == "win32":
        argv = _powershell(_WIN_PICK)
    else:
        _desktop()
        if zenity := which("zenity"):
            argv = [zenity, "--file-selection", f"--filename={cwd}/"]
        elif kdialog := which("kdialog"):
            argv = [kdialog, "--getopenfilename", str(cwd)]
        else:
            raise ValueError("文件选择需要 zenity 或 kdialog, 也可手动输入文件路径")
    raw = _run(argv, cwd=cwd)
    try:
        name = raw.removesuffix(b"\n").decode("utf-8")
    except UnicodeError as exc:
        raise ValueError("无法解析所选文件路径") from exc
    if not name:
        return None
    path = cwd / name
    if not path.is_file():
        raise ValueError("所选文件不存在或不是普通文件")
    return path


def _linux_image() -> bytes:
    _desktop()
    if os.getenv("WAYLAND_DISPLAY") and (wl := which("wl-paste")):
        listing = [wl, "--list-types"]
        read = [wl, "--no-newline", "--type"]
    elif os.getenv("DISPLAY") and (xclip := which("xclip")):
        read = [xclip, "-selection", "clipboard", "-out", "-target"]
        listing = [*read, "TARGETS"]
    else:
        raise ValueError("读取剪贴板需要 wl-paste (Wayland) 或 xclip (X11)")
    types = _run(listing, listing=True).decode("ascii", errors="replace").splitlines()
    for mime in _FORMATS:
        if mime in types:
            return _run([*read, mime])
    if any(t.startswith("image/") for t in types):
        raise ValueError(_UNSUPPORTED)
    return b""


@dataclass(frozen=True, slots=True)
class Attachment:
    name: str
    data: str
    image_type: str = ""

    def payload(self) -> Row:
        if self.image_type:
            return {"mime_type": self.image_type, "data": self.data}
        return {"name": self.name, "data": self.data}


def add_attachment(draft: list[Attachment], item: Attachment) -> None:
    images = sum(bool(a.image_type) for a in draft)
    if item.image_type and images >= MAX_IMAGES:
        raise ValueError(f"一次最多 {MAX_IMAGES} 张图片")
    if not item.image_type and len(draft) - images >= MAX_FILES:
        raise ValueError(f"一次最多 {MAX_FILES} 个附件")
    draft.append(item)


def selected_file(path: Path) -> Attachment:
    image = path.suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp"}
    with path.open("rb") as stream:
        data = stream.read((MAX_IMAGE_BYTES if image else MAX_FILE_BYTES) + 1)
    if image:
        return image_attachment(data, path.name)
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("文件不能为空或超过 10MB")
    return Attachment(path.name, base64.b64encode(data).decode("ascii"))


def clipboard_image() -> Attachment | None:
    """无图返回 None, 系统或格式错误抛出 ValueError。"""
    if platform == "darwin":
        data = _run(["osascript", "-l", "JavaScript", "-e", _MAC_IMAGE])
    elif platform == "win32":
        data = _run(_powershell(_WIN_IMAGE))
    else:
        data = _linux_image()
    return image_attachment(data) if data else None


def image_attachment(data: bytes, name: str = "剪贴板图片") -> Attachment:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("图片超过 5MB 上限")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError(_UNSUPPORTED)
    return Attachment(name, base64.b64encode(data).decode("ascii"), mime)
