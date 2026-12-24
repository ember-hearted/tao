"""File associations. The caller verifies picker provenance and workspace containment."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ai.message import JsonValue
from ai.process import spawn

_GROUPS = {
    "code": "py pyw js mjs cjs jsx ts tsx vue svelte html htm css scss less json jsonc xml yaml "
    "yml toml sql sh bash zsh fish ps1 cmd bat rb php go rs c h cc cpp hpp cs swift java kt kts "
    "dart lua pl r scala gradle fs vb zig ex exs asm ipynb graphql diff patch",
    "image": "jpg jpeg png gif bmp tif tiff webp avif svg ico heic heif psd raw",
    "document": "pdf doc docx xls xlsx ppt pptx odt ods odp rtf epub pages numbers key",
    "audio": "mp3 wav aac m4a flac ogg opus wma aiff mid",
    "video": "mp4 mov webm avi mkv m4v mpg mpeg wmv flv",
    "archive": "zip rar 7z tar tgz gz bz2 xz zst cab iso",
    "text": "txt md markdown log csv tsv ini cfg conf rst env tex srt",
}
_KIND = {f".{ext}": kind for kind, extensions in _GROUPS.items() for ext in extensions.split()}


def _names(names: str) -> set[str]:
    return set(names.split())


_SCRIPTS = _names(
    "py pyw pyz pyc pyo js jse mjs cjs ts vbs vbe vb wsf wsh wsc ps1 ps1xml psm1 psd1 psc1 "
    "sh bash zsh fish csh ksh command run pl pm rb php lua tcl r groovy swift scpt applescript "
    "workflow bat cmd ahk au3 jar jnlp class gadget desktop hta application appref-ms "
    "pyzw pyz pywz vba sct psc2 ps2 ps2xml msh msh1 msh2 vsmacros ws wsf regedit"
)
_EXECUTABLES = _names(
    "exe com scr pif msi msp mst msix appx appxbundle msixbundle appinstaller reg cpl dll sys "
    "inf ins isp msc lnk url scf library-ms search-ms diagcab chm hlp settingcontent-ms "
    "app appimage dmg pkg deb rpm service code-workspace apk action appxupload xll xlam"
)
_GOTO = {"code", "code - insiders", "code-insiders", "visual studio code", "cursor", "codium"}
_EDITORS = _GOTO | {
    "notepad",
    "notepad++",
    "notepad3",
    "sublime_text",
    "sublime text",
    "textedit",
    "bbedit",
    "gedit",
    "kate",
    "mousepad",
    "xed",
    "gnome-text-editor",
    "leafpad",
    "zed",
    "vscodium",
}
# Users can choose specialist native viewers, but not command runners as viewers.
_RUNNERS = _names(
    "cmd powershell pwsh wscript cscript mshta rundll32 regsvr32 msiexec wt terminal "
    "sh bash dash zsh fish ksh csh env xargs sudo doas busybox open xdg-open osascript "
    "node nodejs deno bun ruby perl php java javaw lua py python pythonw tclsh dotnet"
)


def _app_name(path: Path) -> str:
    name = path.name.lower()
    if sys.platform == "win32":
        if not name.endswith(".exe") or ":" in str(path)[2:]:
            raise ValueError("请选择本机 .exe 应用")
        name = name[:-4]
    elif sys.platform == "darwin" and name.endswith(".app"):
        name = name[:-4]
    name = name.removesuffix(".exe")
    if name in _RUNNERS or re.fullmatch(r"pythonw?[\d.]+", name) or name.endswith((".bat", ".cmd")):
        raise ValueError("不能用命令解释器打开文件")
    return name


def _choice(value: object, special: str = "preview") -> str:
    if not isinstance(value, str):
        raise ValueError("打开方式必须是字符串")
    if value in (special, "system"):
        return value
    path = Path(value)
    if (
        not path.is_absolute()
        or value.startswith(("//", "\\\\"))
        or ".." in path.parts
        or re.search(r'[\x00-\x1f"<>|?*]', value)
    ):
        raise ValueError("请选择本机应用的绝对路径")
    _app_name(path)
    return str(path)


def _mapping(value: object) -> dict[object, object]:
    if not isinstance(value, dict):
        raise ValueError("打开方式设置必须是对象")
    return cast("dict[object, object]", value)


def validate_settings(value: object) -> dict[str, JsonValue]:
    data = _mapping(value)
    if data.keys() - {"default", "fallback", "rules"}:
        raise ValueError("未知的打开方式设置")
    rules: dict[str, JsonValue] = {}
    for key, app in _mapping(data.get("rules", {})).items():
        if not isinstance(key, str):
            raise ValueError("无效的文件类型")
        key = key.lower()
        if key in rules or (key not in _GROUPS and not re.fullmatch(r"(?:\.[\w+-]+)+", key)):
            raise ValueError("无效或重复的文件类型")
        rules[key] = _choice(app)
    return {
        "default": _choice(data.get("default", "preview")),
        "fallback": _choice(data.get("fallback", "ask"), "ask"),
        "rules": rules,
    }


def preferred(name: str, settings: dict[str, JsonValue]) -> str:
    data = validate_settings(settings)
    rules = data["rules"]
    assert isinstance(rules, dict)
    filename = Path(name).name.lower()
    matches = (key for key in rules if key.startswith(".") and filename.endswith(key))
    extension = max(matches, key=len, default="")
    kind = _KIND.get(Path(filename).suffix, "")
    return str(rules.get(extension, rules.get(kind, data["default"])))


def _installed(app: str) -> Path:
    path = Path(app).resolve(strict=True)
    _app_name(path)
    if sys.platform == "darwin" and path.suffix.lower() == ".app" and path.is_dir():
        return path
    if not path.is_file() or not os.access(path, os.X_OK):
        raise OSError("应用不可执行")
    with path.open("rb") as stream:
        header = stream.read(4)
    if sys.platform == "darwin":
        native = header in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
    else:
        native = header.startswith(b"MZ") if os.name == "nt" else header == b"\x7fELF"
    if not native:
        raise ValueError("请选择本机可执行应用")
    return path


def _start(app: Path, target: Path, line: int) -> None:
    if sys.platform == "darwin" and app.suffix.lower() == ".app":
        argv = ["/usr/bin/open", "-a", str(app), str(target)]
    elif line > 0 and _app_name(app) in _GOTO:
        argv = [str(app), "--goto", f"{target}:{line}"]
    else:
        argv = [str(app), str(target)]
    process = spawn(argv, cwd=str(app.parent))
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None:
            pipe.close()
    try:
        status = process.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        return
    if status:
        raise OSError(f"应用启动失败: {status}")


def launch(
    target: Path,
    settings: dict[str, JsonValue],
    mode: str,
    line: int,
    system: Callable[[Path], None],
) -> None:
    if mode not in ("preferred", "fallback", "external", "system", "choose"):
        raise ValueError("未知的打开模式")
    data = validate_settings(settings)
    fallback = str(data["fallback"])
    if mode == "fallback" and fallback == "ask":
        raise ValueError("请先选择备用应用")
    if os.name == "nt" and ":" in str(target.absolute())[2:]:
        raise ValueError("无效的文件路径")
    target = target.resolve(strict=True)
    if not target.is_file() or target.name.endswith((".", " ")):
        raise ValueError("请选择普通文件")
    ext = target.name.lower().rsplit(".", 1)[-1]
    if ext in _EXECUTABLES:
        raise ValueError("不能打开可执行文件或快捷方式")
    script = ext in _SCRIPTS or (os.name != "nt" and os.access(target, os.X_OK))
    if not script:
        with target.open("rb") as stream:
            header = stream.read(4)
        script = header.startswith((b"#!", b"MZ", b"\x7fELF"))
    choices: list[str] = []
    if mode in ("preferred", "external", "choose"):
        choices.append(preferred(target.name, data))
    if mode not in ("system", "choose"):
        choices.append(fallback)
    if mode != "choose":
        choices.append("system")
    seen: set[Path] = set()
    failure: OSError | ValueError = OSError("没有可用的打开方式")
    for choice in dict.fromkeys(choices):
        if choice in ("ask", "preview"):
            continue
        try:
            if choice == "system":
                if script:
                    raise ValueError("脚本只能使用安全编辑器打开")
                return system(target)
            app = _installed(choice)
            if app == target:
                raise ValueError("应用不能打开自身")
            if app in seen:
                continue
            seen.add(app)
            if script and _app_name(app) not in _EDITORS:
                raise ValueError("脚本只能使用安全编辑器打开")
            _start(app, target, line)
            return
        except (OSError, ValueError) as error:
            failure = error
    raise failure


def _choose() -> str | None:
    if sys.platform == "darwin":
        script = (
            'try\nreturn POSIX path of (choose file of type {"com.apple.application-bundle"})'
            '\non error number -128\nreturn ""\nend try'
        )
        process = spawn(["/usr/bin/osascript", "-e", script])
        output, _ = process.communicate()
        if process.returncode:
            raise OSError("无法打开应用选择框")
        return output.decode().rstrip("\n") or None
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError as error:
        raise OSError("当前 Python 没有 tkinter") from error
    try:
        root = tk.Tk()
        try:
            root.withdraw()
            pattern = "*.exe" if os.name == "nt" else "*"
            return (
                filedialog.askopenfilename(
                    parent=root, title="选择打开文件的应用", filetypes=[("应用程序", pattern)]
                )
                or None
            )
        finally:
            root.destroy()
    except tk.TclError as error:
        raise OSError("无法打开应用选择框") from error


def pick_application() -> str | None:
    selected = _choose()
    if not selected:
        return None
    return str(_installed(_choice(selected)))
