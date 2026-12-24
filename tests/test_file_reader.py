import base64
import os
import tempfile
import unittest
from pathlib import Path

from app.web.file_reader import (
    Preview,
    PreviewError,
    containing_directory,
    read_preview,
    resolve_directory,
    resolve_file,
)


class FileReaderTest(unittest.TestCase):
    def setUp(self) -> None:
        Path("temp").mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir="temp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "work"
        self.root.mkdir()
        self.file = self.root / "notes.txt"

    def test_absolute_path_and_line(self) -> None:
        self.file.write_bytes("一\r\n二\n三".encode())
        self.assertEqual(
            read_preview(self.root, str(self.file), line=2),
            Preview("text", "二\n三", 5, None, 12, 2, "text/plain", "notes.txt"),
        )
        self.assertEqual(read_preview(self.root, self.file.name, offset=6).offset, 5)
        self.assertEqual(read_preview(self.root, self.file.name, offset=4).offset, 3)

    def test_continuation(self) -> None:
        for edge in ("😀", "\r\n"):
            prefix = "a\n" + "x" * 65533
            self.file.write_bytes((prefix + edge + "尾").encode())
            first = read_preview(self.root, self.file.name)
            self.assertEqual(first.data, prefix)
            self.assertEqual(first.next_offset, 65535)
            assert first.next_offset is not None
            last = read_preview(self.root, self.file.name, offset=first.next_offset)
            self.assertEqual((last.line, last.data, last.next_offset), (2, edge + "尾", None))

    def test_empty_and_invalid_positions(self) -> None:
        self.file.touch()
        self.assertEqual(read_preview(self.root, self.file.name).data, "")
        for offset, line in [(-1, 1), (1, 1), (0, 0), (0, 2)]:
            with self.assertRaises(PreviewError):
                read_preview(self.root, self.file.name, offset=offset, line=line)

    def test_scan_limit(self) -> None:
        with self.file.open("wb") as stream:
            for _ in range(144):
                stream.write(b"x" * 65536)
        with self.assertRaisesRegex(PreviewError, "扫描"):
            read_preview(self.root, self.file.name, line=2)

    def test_blocked_paths(self) -> None:
        outside = self.root.parent / "outside"
        outside.write_bytes(b"private")
        for name in (".git/config", ".TAO/private", "sub/.env.local", ".env", ".ssh/id_rsa"):
            target = self.root / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(b"private")
            with self.assertRaises(PreviewError):
                read_preview(self.root, name)
        for path in (
            "../outside",
            str(outside),
            "missing",
            "sub",
            "//host/share",
            r"\\.\NUL",
            "CON.txt",
            "COM1",
            "file:stream",
            "bad\x00path",
        ):
            with self.assertRaises(PreviewError) as caught:
                read_preview(self.root, path)
            self.assertNotIn(path, str(caught.exception))
            self.assertNotIn(str(self.root), str(caught.exception))

    def test_resolve_file_boundary(self) -> None:
        self.file.write_bytes(b"hello")
        target, relative = resolve_file(self.root, self.file.name)
        self.assertEqual((target, relative), (self.file.resolve(), self.file.name))
        self.file.unlink()
        self.file.mkdir()
        with self.assertRaises(PreviewError):
            resolve_file(self.root, self.file.name)
        for path in ("../outside", ".tao/private", "missing"):
            with self.assertRaises(PreviewError) as caught:
                resolve_file(self.root, path)
            self.assertNotIn(path, str(caught.exception))
            self.assertNotIn(str(self.root), str(caught.exception))

    def test_containing_directory_stays_inside_root(self) -> None:
        folder = self.root / "src"
        folder.mkdir()
        file = folder / "app.py"
        file.write_bytes(b"print('hi')\n")
        self.assertEqual(containing_directory(self.root, "src/app.py"), folder.resolve())
        self.assertEqual(containing_directory(self.root, "src/missing.py"), folder.resolve())
        self.assertEqual(containing_directory(self.root, "src"), folder.resolve())
        self.assertEqual(containing_directory(self.root, "missing.py"), self.root)
        self.assertEqual(resolve_directory(self.root, "src"), (folder.resolve(), "src"))
        for path in ("../outside", ".tao/private", ".git/config"):
            with self.assertRaises(PreviewError) as caught:
                containing_directory(self.root, path + "/x.py")
            self.assertNotIn(path, str(caught.exception))
            self.assertNotIn(str(self.root), str(caught.exception))

    def test_resolve_file_rejects_symlink(self) -> None:
        self.file.write_bytes(b"hello")
        link = self.root / "link.txt"
        try:
            link.symlink_to(self.file)
        except OSError:
            self.skipTest("无法创建符号链接")
        with self.assertRaises(PreviewError):
            resolve_file(self.root, link.name)

    def test_link_escape(self) -> None:
        outside = self.root.parent / "outside"
        outside.write_bytes(b"private")
        try:
            self.file.symlink_to(outside)
        except OSError:
            self.skipTest("无法创建符号链接")
        with self.assertRaises(PreviewError):
            read_preview(self.root, self.file.name)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "无 FIFO")
    def test_fifo(self) -> None:
        if os.name != "nt":
            os.mkfifo(self.file)
        with self.assertRaises(PreviewError):
            read_preview(self.root, self.file.name)

    def test_binary(self) -> None:
        for data in (b"abc\0", b"\xff", b"\xe4\xb8", b"\x01\x02"):
            self.file.write_bytes(data)
            with self.assertRaises(PreviewError):
                read_preview(self.root, self.file.name)

    def test_images(self) -> None:
        for ext, mime, data in (
            ("PNG", "png", b"\x89PNG\r\n\x1a\n"),
            ("jpg", "jpeg", b"\xff\xd8\xff"),
            ("gif", "gif", b"GIF89a"),
            ("webp", "webp", b"RIFF1234WEBP"),
        ):
            target = self.root / f"pic.{ext}"
            target.write_bytes(data)
            result = read_preview(self.root, target.name)
            self.assertEqual((result.kind, result.mime), ("image", f"image/{mime}"))
            self.assertEqual(base64.b64decode(result.data), data)
            self.assertIsNone(result.next_offset)
            target.write_bytes(b"not an image")
            with self.assertRaises(PreviewError):
                read_preview(self.root, target.name)

    def test_image_limit(self) -> None:
        target = self.root / "big.gif"
        with target.open("wb") as stream:
            stream.write(b"GIF87a")
            stream.truncate((5 << 20) + 1)
        with self.assertRaises(PreviewError):
            read_preview(self.root, target.name)
