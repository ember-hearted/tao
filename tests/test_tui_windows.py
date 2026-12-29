"""在独立控制台回放 Windows 按键, 不向运行 pytest 的终端写入输入。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_WINDOWS_INPUT = r"""
import os
import sys
from dataclasses import replace
from unittest.mock import patch

from app.tui_media import image_attachment

import win32api
import win32con as vk
import win32console as win
import win32file
from test_tui import IDLE, Interactive, run_tui

handles = []
for std, name in [(-10, 'CONIN$'), (-11, 'CONOUT$')]:
    handle = win32file.CreateFile(name, vk.GENERIC_READ | vk.GENERIC_WRITE, 3, None, 3, 0, None)
    handles.append(handle)
    win32api.SetStdHandle(std, handle)
stdin, stdout = win.GetStdHandle(-10), win.GetStdHandle(-11)
modes = stdin.GetConsoleMode(), stdout.GetConsoleMode()


def press(code, char='\0', state=0, repeat=1):
    event = win.PyINPUT_RECORDType(win.KEY_EVENT)
    event.KeyDown = True
    event.VirtualKeyCode = code
    event.Char = char
    event.ControlKeyState = state
    event.RepeatCount = repeat
    stdin.WriteConsoleInput([event])
    event.KeyDown = False
    stdin.WriteConsoleInput([event])


sys.stdin = open('CONIN$', 'r', encoding='utf8')
sys.stdout = open('CONOUT$', 'w', encoding='utf8')
os.environ.update(COLUMNS='90', LINES='18')
client = Interactive(replace(IDLE, thinking='medium'))
ctrl = vk.LEFT_CTRL_PRESSED
shift = vk.SHIFT_PRESSED
press(0, '删')
press(ord('U'), '\x15', ctrl)
for char in '深错字':
    press(0, char)
press(vk.VK_BACK, '\b')
press(vk.VK_LEFT)
press(vk.VK_DELETE)
press(0, '圳')
press(ord('V'), 'v', vk.LEFT_ALT_PRESSED)
press(vk.VK_BACK, '\b')
press(0xBF, state=ctrl)  # Ctrl+/ 打开帮助, 回车应关闭帮助而不是发送草稿。
press(vk.VK_RETURN, '\r')
press(ord('L'), '\x0c', ctrl)
press(ord('B'), 'b')
press(vk.VK_RETURN, '\r')
press(vk.VK_TAB, '\t', shift)
press(vk.VK_RETURN, '\r', shift)
press(ord('A'), 'a', repeat=2)
press(0, 'à')
press(0, '\ud83d')
press(0, '\ude80')
press(vk.VK_RETURN, '\r')
press(ord('D'), '\x04', ctrl)
with patch("app.tui.clipboard_image", return_value=image_attachment(b"GIF89a")) as clipboard:
    assert run_tui(client) == 0
    clipboard.assert_called_once_with()
assert client.requests == [
    ('existing', '/settings model local/b'),
    ('existing', '/settings thinking high'),
    ('existing', '深圳\naaà🚀'),
], ascii(client.requests)
client = Interactive(
    replace(IDLE, running=True, turn_id="t", queued=[{"id": "q", "text": "接着做"}])
)
press(vk.VK_UP, state=ctrl)
press(vk.VK_ESCAPE, '\x1b')
press(ord('D'), '\x04', ctrl)
with patch.object(client, "take", return_value=("接着做", [])) as take:
    assert run_tui(client) == 0
    take.assert_called_once_with("existing", "t", "q")
assert client.actions == [("cancel", "existing", "t")], ascii(client.actions)
assert (stdin.GetConsoleMode(), stdout.GetConsoleMode()) == modes
"""


@pytest.mark.skipif(os.name != "nt", reason="requires a Windows console")
def test_windows_keyboard_preserves_text_editing_and_modifiers() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _WINDOWS_INPUT],
        cwd=Path(__file__).parent,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
