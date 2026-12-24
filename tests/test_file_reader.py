import io
import os
import tarfile
import tempfile
import unittest
import zipfile
from collections.abc import Mapping
from pathlib import Path
from textwrap import dedent

from app.files import reader
from app.files.resolver import read_position
from app.web.file_reader import (
    Preview,
    PreviewError,
    containing_directory,
    read_preview,
    read_raw,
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

    def write_zip(self, name: str, entries: Mapping[str, str | bytes]) -> Path:
        target = self.root / name
        with zipfile.ZipFile(target, "w") as archive:
            for entry, content in entries.items():
                archive.writestr(entry, content)
        return target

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

    def test_position_only_recovers_stale_lines(self) -> None:
        self.assertIs(read_preview, reader.read_preview)
        for encoding in ("utf-8", "utf-16"):
            self.file.write_bytes("one\ntwo".encode(encoding))
            page = read_position(self.root, self.file.name, offset=0, line=3)
            self.assertEqual((page.data, page.line, page.offset), ("one\ntwo", 1, 0))
            self.assertEqual(read_position(self.root, self.file.name, offset=0, line=2).data, "two")
            for offset, line in ((0, 0), (-1, 3), (100, 3)):
                with self.assertRaises(PreviewError):
                    read_position(self.root, self.file.name, offset=offset, line=line)
        with self.assertRaises(PreviewError):
            read_position(self.root, ".env", offset=0, line=3)

    def test_position_binary_hex_is_bounded(self) -> None:
        payload = bytes(range(256)) * 1024
        self.file.write_bytes(payload)
        page = read_position(self.root, self.file.name, offset=0, line=1)
        self.assertEqual((page.kind, page.size), ("binary", len(payload)))
        self.assertEqual(bytes.fromhex(page.data), payload[:512])

    def test_scan_limit(self) -> None:
        with self.file.open("wb") as stream:
            for _ in range(144):
                stream.write(b"x" * 65536)
        with self.assertRaisesRegex(PreviewError, "扫描"):
            read_preview(self.root, self.file.name, line=2)
        with self.assertRaisesRegex(PreviewError, "扫描"):
            read_position(self.root, self.file.name, offset=0, line=2)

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

    def test_utf8_bom(self) -> None:
        text = "第一行\n第二行\n"
        self.file.write_bytes(b"\xef\xbb\xbf" + text.encode())
        result = read_preview(self.root, self.file.name)
        self.assertEqual(
            (result.kind, result.data, result.offset, result.next_offset, result.line),
            ("text", text, 0, None, 1),
        )
        second = read_preview(self.root, self.file.name, line=2)
        self.assertEqual((second.data, second.line), ("第二行\n", 2))

    def test_utf16_and_utf32_bom(self) -> None:
        text = "第一行\n第二行\n第三行"
        for codec, bom, name in (
            ("utf-16-le", b"\xff\xfe", "le16.txt"),
            ("utf-16-be", b"\xfe\xff", "be16.txt"),
            ("utf-32-le", b"\xff\xfe\x00\x00", "le32.txt"),
            ("utf-32-be", b"\x00\x00\xfe\xff", "be32.txt"),
        ):
            target = self.root / name
            payload = bom + text.encode(codec)
            target.write_bytes(payload)
            result = read_preview(self.root, target.name)
            self.assertEqual(
                (result.kind, result.data, result.offset, result.next_offset, result.size),
                ("text", text, 0, None, len(payload)),
                name,
            )
            second = read_preview(self.root, target.name, line=2)
            self.assertEqual(
                (second.data, second.offset, second.next_offset, second.line),
                ("第二行\n第三行", 0, None, 2),
                name,
            )

    def test_gb18030_and_latin1_fallbacks(self) -> None:
        self.file.write_bytes("第一行\n第二行".encode("gb18030"))
        result = read_preview(self.root, self.file.name)
        self.assertEqual((result.kind, result.data), ("text", "第一行\n第二行"))
        self.assertEqual(read_preview(self.root, self.file.name, line=2).data, "第二行")
        latin = self.root / "latin.txt"
        latin.write_bytes("café\nnaïve\n".encode("latin-1"))
        result = read_preview(self.root, latin.name)
        self.assertEqual((result.kind, result.data), ("text", "café\nnaïve\n"))
        isolated = self.root / "isolated.txt"
        isolated.write_bytes("naïve\npiñata\n".encode("latin-1"))
        result = read_preview(self.root, isolated.name)
        self.assertEqual((result.kind, result.data), ("text", "naïve\npiñata\n"))

    def test_gb18030_byte_paging(self) -> None:
        text = "a" + "中" * 40000
        self.file.write_bytes(text.encode("gb18030"))
        first = read_preview(self.root, self.file.name)
        self.assertEqual(first.data, "a" + "中" * 32767)
        self.assertEqual(first.next_offset, 65535)
        assert first.next_offset is not None
        last = read_preview(self.root, self.file.name, offset=first.next_offset)
        self.assertEqual(last.offset, 65535)
        self.assertTrue(last.data.startswith("中"))
        self.assertEqual(last.data, "中" * 7233)

    def test_ascii_head_then_gb18030_paging(self) -> None:
        self.file.write_bytes(("x" * 65536 + "的的").encode("gb18030"))
        first = read_preview(self.root, self.file.name)
        self.assertEqual((first.data, first.next_offset), ("x" * 65536, 65536))
        assert first.next_offset is not None
        last = read_preview(self.root, self.file.name, offset=first.next_offset)
        self.assertEqual((last.data, last.next_offset), ("的的", None))

    def test_text_with_weak_magic_stays_text(self) -> None:
        for text in ("BMW is a car\n", "ID3 tags explained\n", "fLaC codec\n", "OggS stream\n"):
            # 按字节写, 避免 Windows 文本模式把 \n 换成 \r\n.
            self.file.write_bytes(text.encode("utf-8"))
            result = read_preview(self.root, self.file.name)
            self.assertEqual((result.kind, result.data), ("text", text), text)

    def test_binary(self) -> None:
        for data in (b"abc\0", b"\x01\x02", b"a\x7fb"):
            self.file.write_bytes(data)
            result = read_preview(self.root, self.file.name)
            self.assertEqual(
                (result.kind, result.data, result.mime, result.offset, result.next_offset),
                ("binary", "", "application/octet-stream", 0, None),
            )

    def test_structured_files(self) -> None:
        cases = (
            ("data.csv", "csv", "text/csv", "a,b\n1,2\n"),
            ("data.tsv", "tsv", "text/tab-separated-values", "a\tb\n1\t2\n"),
            ("data.json", "json", "application/json", '{"a": [1, 2], "b": "中文"}'),
        )
        for name, kind, mime, text in cases:
            target = self.root / name
            target.write_bytes(text.encode())
            result = read_preview(self.root, target.name)
            self.assertEqual(
                (result.kind, result.mime, result.data, result.offset, result.next_offset),
                (kind, mime, text, 0, None),
            )
        big = self.root / "big.json"
        big.write_bytes(b"x" * (512 * 1024 + 1))
        result = read_preview(self.root, big.name)
        self.assertEqual((result.kind, result.mime), ("text", "text/plain"))
        self.assertEqual(result.offset, 0)
        self.assertIsNotNone(result.next_offset)

    def test_media_metadata(self) -> None:
        cases = (
            ("doc.pdf", b"%PDF-1.4\n%%EOF", "pdf", "application/pdf"),
            ("song.mp3", b"ID3\x04\x00", "audio", "audio/mpeg"),
            ("clip.mp4", b"\x00\x00\x00\x18ftypmp42", "video", "video/mp4"),
        )
        for name, data, kind, mime in cases:
            target = self.root / name
            target.write_bytes(data)
            result = read_preview(self.root, target.name)
            self.assertEqual(
                (result.kind, result.mime, result.data, result.offset, result.next_offset),
                (kind, mime, "", 0, None),
            )

    def test_images(self) -> None:
        cases = (
            ("pic.PNG", "image/png", b"\x89PNG\r\n\x1a\n"),
            ("pic.jpg", "image/jpeg", b"\xff\xd8\xff"),
            ("pic.gif", "image/gif", b"GIF89a"),
            ("pic.webp", "image/webp", b"RIFF1234WEBP"),
            ("pic.bmp", "image/bmp", b"BM"),
            ("pic.ico", "image/x-icon", b"\x00\x00\x01\x00"),
            ("pic.avif", "image/avif", b"\x00\x00\x00\x1cftypavif"),
        )
        for name, mime, data in cases:
            target = self.root / name
            target.write_bytes(data)
            result = read_preview(self.root, target.name)
            self.assertEqual(
                (result.kind, result.mime, result.data, result.offset, result.next_offset),
                ("image", mime, "", 0, None),
            )
        target = self.root / "mismatch.png"
        target.write_bytes(b"not an image")
        self.assertEqual(read_preview(self.root, target.name).kind, "text")

    def test_large_image_preview_and_raw(self) -> None:
        target = self.root / "big.gif"
        with target.open("wb") as stream:
            stream.write(b"GIF87a")
            stream.truncate((5 << 20) + 1)
        result = read_preview(self.root, target.name)
        self.assertEqual((result.kind, result.mime, result.data), ("image", "image/gif", ""))
        raw = read_raw(self.root, target.name)
        self.assertEqual((raw.kind, raw.mime, raw.size), ("image", "image/gif", (5 << 20) + 1))

    def test_docx_extraction(self) -> None:
        xml = dedent(
            """\
            <?xml version="1.0" encoding="UTF-8" standalone="yes"?>
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body>
                <w:p><w:r><w:t>第一段</w:t></w:r></w:p>
                <w:p><w:r><w:t>第二段</w:t></w:r></w:p>
                <w:tbl>
                  <w:tr>
                    <w:tc><w:p><w:r><w:t>名称</w:t></w:r></w:p></w:tc>
                    <w:tc><w:p><w:r><w:t>值</w:t></w:r></w:p></w:tc>
                  </w:tr>
                  <w:tr>
                    <w:tc><w:p><w:r><w:t>a|b</w:t><w:br/><w:t>c</w:t></w:r></w:p></w:tc>
                    <w:tc><w:p><w:r><w:t>1</w:t></w:r></w:p></w:tc>
                  </w:tr>
                </w:tbl>
              </w:body>
            </w:document>
            """
        )
        target = self.write_zip("doc.docx", {"word/document.xml": xml})
        result = read_preview(self.root, target.name)
        self.assertEqual(
            (result.kind, result.offset, result.next_offset, result.line),
            ("document", 0, None, 1),
        )
        for expected in (
            "第一段",
            "第二段",
            "| 名称 | 值 |",
            "| --- | --- |",
            "| a\\|b c | 1 |",
        ):
            self.assertIn(expected, result.data)

    def test_xlsx_shared_strings(self) -> None:
        entries = {
            "xl/sharedStrings.xml": dedent(
                """\
                <sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
                  <si><t>名称</t></si>
                  <si><t>数量</t></si>
                  <si><t>苹果</t></si>
                  <si><r><t>香</t></r><r><t>蕉</t></r></si>
                </sst>
                """
            ),
            "xl/workbook.xml": dedent(
                """\
                <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
                  <sheets><sheet name="水果" sheetId="1" r:id="rId1"/></sheets>
                </workbook>
                """
            ),
            "xl/_rels/workbook.xml.rels": dedent(
                """\
                <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                  <Relationship Id="rId1" Target="worksheets/sheet1.xml"/>
                </Relationships>
                """
            ),
            "xl/worksheets/sheet1.xml": dedent(
                """\
                <worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
                  <sheetData>
                    <row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>
                    <row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>3</v></c></row>
                    <row r="3"><c r="A3" t="s"><v>3</v></c><c r="B3"><v>4</v></c></row>
                  </sheetData>
                </worksheet>
                """
            ),
        }
        target = self.write_zip("sheet.xlsx", entries)
        result = read_preview(self.root, target.name)
        self.assertEqual(
            (result.kind, result.mime),
            (
                "document",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        )
        for expected in ("## 水果", "| 名称 | 数量 |", "| 苹果 | 3 |", "| 香蕉 | 4 |"):
            self.assertIn(expected, result.data)

    def test_pptx_slides(self) -> None:
        slide = dedent(
            """\
            <p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
              <p:cSld><p:spTree><p:sp><p:txBody>
                <a:p><a:r><a:t>{title}</a:t></a:r></a:p>
                <a:p><a:r><a:t>{body}</a:t></a:r></a:p>
              </p:txBody></p:sp></p:spTree></p:cSld>
            </p:sld>
            """
        )
        target = self.write_zip(
            "deck.pptx",
            {
                "ppt/slides/slide2.xml": slide.format(title="第二页", body="正文二"),
                "ppt/slides/slide1.xml": slide.format(title="标题", body="正文"),
            },
        )
        result = read_preview(self.root, target.name)
        self.assertEqual(result.kind, "document")
        for expected in ("## 幻灯片 1", "## 幻灯片 2", "标题", "正文", "第二页", "正文二"):
            self.assertIn(expected, result.data)
        self.assertLess(result.data.index("## 幻灯片 1"), result.data.index("## 幻灯片 2"))

    def test_xlsx_bounds_cells_and_rows(self) -> None:
        rows = ['<row r="1"><c r="A1"><v>head</v></c><c r="ZZZZZZ1"><v>far</v></c></row>']
        rows.extend(
            f'<row r="{index}"><c r="A{index}"><v>{index}</v></c></row>' for index in range(2, 620)
        )
        entries = {
            "xl/workbook.xml": dedent(
                """\
                <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
                  <sheets><sheet name="big" sheetId="1"/></sheets>
                </workbook>
                """
            ),
            "xl/worksheets/sheet1.xml": (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(rows)}</sheetData></worksheet>"
            ),
        }
        target = self.write_zip("bounded.xlsx", entries)
        result = read_preview(self.root, target.name)
        self.assertEqual(result.kind, "document")
        self.assertTrue(result.data.startswith("## big"))
        self.assertLessEqual(len(result.data.encode("utf-8")), 512 * 1024)

    def test_archive_listings(self) -> None:
        zip_target = self.write_zip("bundle.zip", {"a.txt": "abc", "dir/": ""})
        result = read_preview(self.root, zip_target.name)
        self.assertEqual((result.kind, result.mime), ("document", "application/zip"))
        self.assertIn("a.txt", result.data)
        self.assertIn("dir/", result.data)
        tar_target = self.root / "bundle.tar"
        with tarfile.open(tar_target, "w") as archive:
            info = tarfile.TarInfo("one.txt")
            payload = b"abc"
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        result = read_preview(self.root, tar_target.name)
        self.assertEqual((result.kind, result.mime), ("document", "application/x-tar"))
        self.assertIn("one.txt", result.data)

    def test_corrupt_archive_falls_back_to_binary(self) -> None:
        for name in ("bad.zip", "bad.docx", "bad.xlsx", "bad.tar"):
            target = self.root / name
            target.write_bytes(b"PK\x03\x04broken or not an archive")
            result = read_preview(self.root, target.name)
            self.assertEqual((result.kind, result.data), ("binary", ""), name)

    def test_xml_doctype_rejected(self) -> None:
        xml = dedent(
            """\
            <?xml version="1.0"?>
            <!DOCTYPE w:document [<!ENTITY x "y">]>
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body>
            </w:document>
            """
        )
        target = self.write_zip("unsafe.docx", {"word/document.xml": xml})
        result = read_preview(self.root, target.name)
        self.assertEqual((result.kind, result.data), ("binary", ""))

    def test_extraction_cap(self) -> None:
        paragraph = "字" * 200000
        xml = (
            '<?xml version="1.0"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p></w:body></w:document>"
        )
        target = self.write_zip("large.docx", {"word/document.xml": xml})
        result = read_preview(self.root, target.name)
        self.assertEqual(result.kind, "document")
        self.assertTrue(result.data.endswith("…(内容已截断)"))
        self.assertLessEqual(len(result.data.encode("utf-8")), 512 * 1024)

    def test_raw_rejects_text_and_documents(self) -> None:
        self.file.write_bytes(b"hello")
        with self.assertRaises(PreviewError):
            read_raw(self.root, self.file.name)
        target = self.write_zip("bundle.zip", {"a.txt": "abc"})
        with self.assertRaises(PreviewError):
            read_raw(self.root, target.name)

    def test_raw_returns_binary_and_media_metadata(self) -> None:
        blob = self.root / "blob.bin"
        blob.write_bytes(b"\x00\x01\x02")
        raw = read_raw(self.root, blob.name)
        self.assertEqual(
            (raw.kind, raw.mime, raw.size, raw.path),
            ("binary", "application/octet-stream", 3, "blob.bin"),
        )
        image = self.root / "pic.svg"
        image.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        raw = read_raw(self.root, image.name)
        self.assertEqual((raw.kind, raw.mime), ("image", "image/svg+xml"))
