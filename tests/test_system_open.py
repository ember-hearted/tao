import types
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from unittest import mock

from app.web import system_open
from app.web.system_open import open_with_system


class SystemOpenTest(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path("notes.txt")

    def process(self) -> mock.Mock:
        process = mock.Mock()
        process.stdin, process.stdout, process.stderr = mock.Mock(), mock.Mock(), mock.Mock()
        process.wait.return_value = 0
        return process

    def test_windows_uses_startfile(self) -> None:
        with (
            mock.patch.object(system_open.sys, "platform", "win32"),
            mock.patch.object(system_open.os, "startfile", create=True) as startfile,
            mock.patch.object(system_open, "spawn") as spawn,
        ):
            open_with_system(self.path)
        startfile.assert_called_once_with(str(self.path))
        spawn.assert_not_called()

    def test_windows_without_startfile_raises_oserror(self) -> None:
        with (
            mock.patch.object(system_open.sys, "platform", "win32"),
            mock.patch.object(system_open, "os", types.SimpleNamespace()),
            self.assertRaises(OSError),
        ):
            open_with_system(self.path)

    def test_windows_startfile_error_propagates(self) -> None:
        with (
            mock.patch.object(system_open.sys, "platform", "win32"),
            mock.patch.object(
                system_open.os, "startfile", side_effect=OSError("没有关联应用"), create=True
            ),
            self.assertRaises(OSError),
        ):
            open_with_system(self.path)

    def test_darwin_uses_open_and_closes_pipes(self) -> None:
        process = self.process()
        with (
            mock.patch.object(system_open.sys, "platform", "darwin"),
            mock.patch.object(system_open, "spawn", return_value=process) as spawn,
        ):
            open_with_system(self.path)
        spawn.assert_called_once_with(["open", str(self.path)])
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close.assert_called_once_with()

    def test_other_platforms_use_xdg_open(self) -> None:
        process = self.process()
        with (
            mock.patch.object(system_open.sys, "platform", "linux"),
            mock.patch.object(system_open, "spawn", return_value=process) as spawn,
        ):
            open_with_system(self.path)
        spawn.assert_called_once_with(["xdg-open", str(self.path)])
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close.assert_called_once_with()

    def test_missing_pipes_are_tolerated(self) -> None:
        process = mock.Mock()
        process.stdin = process.stdout = process.stderr = None
        process.wait.return_value = 0
        with (
            mock.patch.object(system_open.sys, "platform", "linux"),
            mock.patch.object(system_open, "spawn", return_value=process),
        ):
            open_with_system(self.path)

    def test_launcher_failure_exit_code_raises_oserror(self) -> None:
        process = self.process()
        process.wait.return_value = 3
        with (
            mock.patch.object(system_open.sys, "platform", "linux"),
            mock.patch.object(system_open, "spawn", return_value=process),
            self.assertRaises(OSError),
        ):
            open_with_system(self.path)

    def test_launcher_still_running_is_treated_as_opened(self) -> None:
        process = self.process()
        process.wait.side_effect = TimeoutExpired("xdg-open", 1.5)
        with (
            mock.patch.object(system_open.sys, "platform", "linux"),
            mock.patch.object(system_open, "spawn", return_value=process),
        ):
            open_with_system(self.path)

    def test_launcher_oserror_propagates(self) -> None:
        with (
            mock.patch.object(system_open.sys, "platform", "linux"),
            mock.patch.object(system_open, "spawn", side_effect=FileNotFoundError("xdg-open")),
            self.assertRaises(OSError),
        ):
            open_with_system(self.path)
