"""图片缩放. 序列化请求前把图片压到模型声明的 resize 限制内.

纯函数: 输入一个 `ImageContent` 与缩放选项, 输出一个 `ImageContent`; 不改消息,
不读全局状态. 同样的输入与选项得到逐字节相同的输出, 所以已在限制内的图片原样
返回, 不会被重复编码.

pi 的文档把这一步放在"新图片进入对话历史之前". 这里放在请求序列化时, 因为适配器
是唯一同时看得到当前模型限制与全部图片 (用户图, 工具结果图, 回放历史) 的地方:
一处改动覆盖用户图与工具结果图两条编码路径, 中途换模型也立刻按新限制出请求. 代价
是每次请求多一次尺寸与 base64 长度检查; 幂等让合规的图直接原样通过, 只有新图与
超限图真正编码一次.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PIL import Image

from .message import ImageContent

# 只借类型做注解. 运行时不导入供应商包, 免得 ai.providers.__init__ 反过来导入
# 适配器与这里形成循环.
if TYPE_CHECKING:
    from .providers.config import ImageResizeOptions

# 模型收图但没写 resize 字段时按 pi 文档的保守缺省: 2000x2000 像素,
# base64 载荷 4.5 MiB, JPEG 质量 80.
DEFAULT_MAX_WIDTH = 2000
DEFAULT_MAX_HEIGHT = 2000
DEFAULT_MAX_BYTES = 4_718_592
DEFAULT_JPEG_QUALITY = 80

# JPEG 只认原生模式, 调色板与 16 位灰度先转 RGB 再编码.
_JPEG_MODES: tuple[str, ...] = ("RGB", "L", "CMYK")
# 字节超限时先降质量, 降到底再缩尺寸; 两段都设上限, 保证有限轮次内收口.
_QUALITY_STEP = 20
_MIN_QUALITY = 40
_MAX_DIMENSION_ROUNDS = 8
_SHRINK_FACTOR = 0.75


@dataclass(frozen=True, slots=True, kw_only=True)
class _Limits:
    """补过缺省值的目标, 编码循环里不再判 None."""

    max_width: int
    max_height: int
    max_bytes: int
    jpeg_quality: int


def resize_image(
    content: ImageContent,
    options: ImageResizeOptions | None = None,
) -> ImageContent:
    """按 options 缩放一张图片内容块. 解码失败或编码失败时原样返回.

    options 为 None 或字段缺省时用保守默认值; 图片已在框内且 base64 载荷未超限时
    返回同一个对象, 字节不变.
    """
    limits = _resolve(options)
    raw = _decode(content.data)
    if raw is None:
        return content
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            if _fits(image.size, limits) and len(content.data) <= limits.max_bytes:
                return content
            outcome = _encode_within(image, limits)
    except (OSError, ValueError, Image.DecompressionBombError):
        return content
    if outcome is None:
        return content
    encoded, mime_type = outcome
    return ImageContent(data=base64.b64encode(encoded).decode("ascii"), mime_type=mime_type)


def _resolve(options: ImageResizeOptions | None) -> _Limits:
    """补缺省值. 只认 None, 0 之类的异常值不悄悄变成默认值."""
    if options is None:
        return _Limits(
            max_width=DEFAULT_MAX_WIDTH,
            max_height=DEFAULT_MAX_HEIGHT,
            max_bytes=DEFAULT_MAX_BYTES,
            jpeg_quality=DEFAULT_JPEG_QUALITY,
        )
    return _Limits(
        max_width=DEFAULT_MAX_WIDTH if options.max_width is None else options.max_width,
        max_height=DEFAULT_MAX_HEIGHT if options.max_height is None else options.max_height,
        max_bytes=DEFAULT_MAX_BYTES if options.max_bytes is None else options.max_bytes,
        jpeg_quality=(
            DEFAULT_JPEG_QUALITY if options.jpeg_quality is None else options.jpeg_quality
        ),
    )


def _decode(data: str) -> bytes | None:
    """严格解 base64. 坏串返回 None, 交给上层原样发, 不打断这一轮."""
    try:
        return base64.b64decode(data, validate=True)
    except ValueError:
        return None


def _fits(size: tuple[int, int], limits: _Limits) -> bool:
    width, height = size
    return width <= limits.max_width and height <= limits.max_height


def _encode_within(image: Image.Image, limits: _Limits) -> tuple[bytes, str] | None:
    """缩到框内并压低字节. 达标返回编码字节与 MIME 类型, 试遍仍超限返回 None.

    limit 是长边上限, 等于等比缩进框内后的长边. 先在它上面按质量阶梯试, 降到底
    仍未达标就把长边再缩一档. 每轮都从原图重采样, 避免多次缩放叠加误差, 也保证
    结果只取决于输入.
    """
    fit = _fit_size(image.size, limits)
    limit = max(fit)
    alpha = _has_alpha(image)
    quality = max(1, min(100, limits.jpeg_quality))
    for _ in range(_MAX_DIMENSION_ROUNDS):
        for quality_step in _quality_ladder(quality, alpha):
            encoded, mime_type = _encode(image, limit, quality_step, alpha)
            if _base64_length(len(encoded)) <= limits.max_bytes:
                return encoded, mime_type
        smaller = max(1, int(limit * _SHRINK_FACTOR))
        if smaller == limit:
            # 长边到 1 还超限, 没有可试的余地了.
            return None
        limit = smaller
    # 轮次用尽仍不达标: 原样发, 比凭空换一版更大的更可预期.
    return None


def _fit_size(size: tuple[int, int], limits: _Limits) -> tuple[int, int]:
    """等比缩到框内, 只缩不放. 取整后不会超出框."""
    width, height = size
    scale = min(1.0, limits.max_width / width, limits.max_height / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def _quality_ladder(quality: int, alpha: bool) -> tuple[int, ...]:
    """质量从配置值往下走. PNG 不认质量, 只试一次."""
    if alpha:
        return (quality,)
    steps: list[int] = []
    for step in range(3):
        candidate = max(_MIN_QUALITY, quality - step * _QUALITY_STEP)
        if candidate not in steps:
            steps.append(candidate)
    return tuple(steps)


def _encode(
    image: Image.Image,
    limit: int,
    quality: int,
    alpha: bool,
) -> tuple[bytes, str]:
    """把长边缩到 limit 再编码. 有透明通道输出 PNG, 其余输出 JPEG."""
    # thumbnail 只缩不放, 用拷贝以免动到调用方传进来的图片对象. 传正方形框,
    # 长边就会恰好落在 limit 上, 也避开宽高比取整时的平局.
    resized = image.copy()
    resized.thumbnail((float(limit), float(limit)), Image.Resampling.LANCZOS, reducing_gap=None)
    buffer = io.BytesIO()
    if alpha:
        resized.save(buffer, format="PNG")
        return buffer.getvalue(), "image/png"
    if resized.mode not in _JPEG_MODES:
        resized = resized.convert("RGB")
    resized.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue(), "image/jpeg"


def _has_alpha(image: Image.Image) -> bool:
    """带 A 通道的算透明; 调色板模式的 transparency 也算."""
    return "A" in image.getbands() or (image.mode == "P" and "transparency" in image.info)


def _base64_length(raw_bytes: int) -> int:
    """标准 base64 的长度, 不真编码一遍."""
    return 4 * ((raw_bytes + 2) // 3)
