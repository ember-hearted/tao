import base64
import io
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import tui_media as media


def available(name: str) -> str:
    return name


@pytest.fixture
def spawn(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(media, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(media, "which", available)
    monkeypatch.setattr(media, "tool_environment", dict)
    mock = Mock()
    monkeypatch.setattr(media, "spawn", mock)
    return mock


def process(data: bytes, status: int = 0, error: bytes = b"") -> Mock:
    proc = Mock(stdout=io.BytesIO(data), stderr=io.BytesIO(error))
    proc.wait.return_value = status
    return proc


@pytest.mark.parametrize(
    "system,tool", [("linux", "zenity"), ("darwin", "osascript"), ("win32", "powershell.exe")]
)
def test_pick_file(
    spawn: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str, tool: str
) -> None:
    monkeypatch.setattr(media, "platform", system)
    path = tmp_path / "空 格's.txt"
    path.touch()
    spawn.return_value = process(f"{path}\n".encode())
    assert media.pick_file(tmp_path) == path
    assert tool in spawn.call_args.args[0][0]


def test_cancel_and_error(spawn: Mock, tmp_path: Path) -> None:
    spawn.side_effect = [process(b"", 1), process(b"", 2), process(b"missing"), FileNotFoundError()]
    assert media.pick_file(tmp_path) is None
    for _ in range(3):
        with pytest.raises(ValueError, match="文件"):
            media.pick_file(tmp_path)


@pytest.mark.parametrize(
    "kind,data",
    [
        ("png", b"\x89PNG\r\n\x1a\n"),
        ("jpeg", b"\xff\xd8\xff"),
        ("gif", b"GIF89a"),
        ("webp", b"RIFF1234WEBP"),
    ],
)
def test_clipboard(spawn: Mock, kind: str, data: bytes) -> None:
    mime = f"image/{kind}"
    spawn.side_effect = [process(f"text/plain\n{mime}\n".encode()), process(data)]
    expected = media.Attachment("剪贴板图片", base64.b64encode(data).decode(), mime)
    assert media.image_attachment(data) == expected
    assert media.clipboard_image() == expected
    assert mime in spawn.call_args.args[0]


def test_image_limits() -> None:
    data = b"GIF87a".ljust(media.MAX_IMAGE_BYTES, b"x")
    assert media.image_attachment(data).image_type == "image/gif"
    with pytest.raises(ValueError, match="5MB"):
        media.image_attachment(data + b"x")
    for invalid in (b"", b"RIFF1234WAVE", b"BM1234", b"<svg/>"):
        with pytest.raises(ValueError, match="PNG"):
            media.image_attachment(invalid)


def test_wayland_text_and_unsupported(spawn: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    spawn.side_effect = [process(b"text/plain"), process(b"image/svg+xml")]
    assert media.clipboard_image() is None
    assert "wl-paste" in spawn.call_args.args[0][0]
    with pytest.raises(ValueError, match="PNG"):
        media.clipboard_image()


@pytest.mark.parametrize("system", ["darwin", "win32"])
def test_native_limits(spawn: Mock, monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(media, "platform", system)
    oversized = process(b"x" * (media.MAX_IMAGE_BYTES + 1))
    spawn.side_effect = [process(b""), process(b"not an image"), oversized]
    assert media.clipboard_image() is None
    with pytest.raises(ValueError, match="PNG"):
        media.clipboard_image()
    with pytest.raises(ValueError, match="5MB"):
        media.clipboard_image()
    oversized.kill.assert_called_once()


def test_no_gui_or_tools(spawn: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DISPLAY")
    with pytest.raises(ValueError, match="图形"):
        media.pick_file(tmp_path)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(media, "which", Mock(return_value=None))
    with pytest.raises(ValueError, match="xclip"):
        media.clipboard_image()
    spawn.assert_not_called()
