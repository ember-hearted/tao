"""图片缩放纯函数自检.

跑法 (在 learn 目录下): `uv run pytest tests/test_images.py -q -o addopts=""`.

覆盖: 尺寸框与 base64 字节预算, alpha 保 PNG, 其余转 JPEG, 幂等, 缺省值,
坏 base64 与坏图片原样返回.
"""

from __future__ import annotations

import base64
import io
import unittest

from PIL import Image

from ai.images import DEFAULT_MAX_BYTES, DEFAULT_MAX_HEIGHT, DEFAULT_MAX_WIDTH, resize_image
from ai.message import ImageContent
from ai.providers.config import ImageResizeOptions

DEFAULT_OPTIONS = ImageResizeOptions(
    max_width=DEFAULT_MAX_WIDTH,
    max_height=DEFAULT_MAX_HEIGHT,
    max_bytes=DEFAULT_MAX_BYTES,
    jpeg_quality=80,
)


def encoded(
    size: tuple[int, int],
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (10, 20, 30),
    image_format: str = "PNG",
) -> str:
    """生成一张图片并返回 base64 文本."""
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, format=image_format)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def describe(data: str) -> tuple[tuple[int, int], str]:
    """解回图片, 给尺寸与模式. 用模式侧证 PNG/JPEG 的通道."""
    raw = base64.b64decode(data)
    with Image.open(io.BytesIO(raw)) as image:
        return image.size, image.mode


class ResizeImageTest(unittest.TestCase):
    def test_large_image_is_scaled_into_the_box(self) -> None:
        content = ImageContent(data=encoded((3000, 2000)), mime_type="image/png")
        out = resize_image(content, DEFAULT_OPTIONS)
        self.assertEqual(describe(out.data), ((2000, 1333), "RGB"))
        self.assertEqual(out.mime_type, "image/jpeg")
        self.assertLessEqual(len(out.data), DEFAULT_MAX_BYTES)

    def test_alpha_image_stays_png(self) -> None:
        content = ImageContent(
            data=encoded((3000, 2000), mode="RGBA", color=(255, 0, 0, 128)),
            mime_type="image/png",
        )
        out = resize_image(content, DEFAULT_OPTIONS)
        self.assertEqual(describe(out.data), ((2000, 1333), "RGBA"))
        self.assertEqual(out.mime_type, "image/png")
        self.assertLessEqual(len(out.data), DEFAULT_MAX_BYTES)

    def test_palette_image_is_converted_to_rgb_jpeg(self) -> None:
        content = ImageContent(data=encoded((300, 300), mode="P"), mime_type="image/png")
        out = resize_image(content, ImageResizeOptions(max_width=100, max_height=100))
        self.assertEqual(describe(out.data), ((100, 100), "RGB"))
        self.assertEqual(out.mime_type, "image/jpeg")

    def test_conforming_image_is_the_same_object(self) -> None:
        content = ImageContent(data=encoded((8, 8)), mime_type="image/png")
        self.assertIs(resize_image(content, DEFAULT_OPTIONS), content)

    def test_output_is_idempotent(self) -> None:
        content = ImageContent(data=encoded((3000, 2000)), mime_type="image/png")
        once = resize_image(content, DEFAULT_OPTIONS)
        twice = resize_image(once, DEFAULT_OPTIONS)
        self.assertIs(twice, once)
        self.assertEqual(twice.data, once.data)
        self.assertEqual(twice.mime_type, once.mime_type)

    def test_missing_options_use_pi_defaults(self) -> None:
        content = ImageContent(data=encoded((2500, 100)), mime_type="image/png")
        out = resize_image(content, None)
        self.assertEqual(describe(out.data), ((DEFAULT_MAX_WIDTH, 80), "RGB"))
        self.assertEqual(out.mime_type, "image/jpeg")

    def test_partial_options_fall_back_per_field(self) -> None:
        content = ImageContent(data=encoded((300, 10)), mime_type="image/png")
        out = resize_image(content, ImageResizeOptions(max_width=100))
        self.assertEqual(describe(out.data), ((100, 3), "RGB"))
        self.assertLessEqual(len(out.data), DEFAULT_MAX_BYTES)

    def test_bad_base64_and_broken_image_are_kept(self) -> None:
        broken = base64.b64encode(b"not an image").decode("ascii")
        for data in ("!!!!", broken):
            content = ImageContent(data=data, mime_type="image/png")
            self.assertIs(resize_image(content, DEFAULT_OPTIONS), content, data)

    def test_unreachable_budget_keeps_original(self) -> None:
        content = ImageContent(data=encoded((4, 4)), mime_type="image/png")
        options = ImageResizeOptions(max_width=8, max_height=8, max_bytes=1)
        self.assertIs(resize_image(content, options), content)


if __name__ == "__main__":
    unittest.main()
