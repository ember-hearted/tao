"""Bounded decoding and resizing before images enter a conversation."""

import base64
from dataclasses import replace
from io import BytesIO

from PIL import Image, ImageOps

from .models import InputLimits

_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
_MAX_UPLOAD = 16 * 1024**2
_MAX_PIXELS = 24_000_000


def split_image(uri: str) -> tuple[str, str]:
    header, sep, data = uri.partition(";base64,")
    if not sep or not header.startswith("data:") or header[5:] not in _FORMATS:
        raise ValueError("expected a PNG, JPEG or WebP data URL")
    return header[5:], data


def _prepare(uri: str, limits: InputLimits) -> str:
    mime, data = split_image(uri)
    if len(data) > 4 * ((_MAX_UPLOAD + 2) // 3):
        raise ValueError("image too large")
    raw = base64.b64decode(data, validate=True)
    if len(raw) > _MAX_UPLOAD:
        raise ValueError("image too large")
    try:
        with Image.open(BytesIO(raw), formats=[_FORMATS[mime]]) as img:
            if img.width * img.height > _MAX_PIXELS or getattr(
                img, "is_animated", False
            ):
                raise ValueError("oversized or animated image")
            img.load()
            if max(img.size) <= limits.max_edge and len(raw) <= limits.max_bytes:
                return uri
            scaled = ImageOps.exif_transpose(img)
    except (Image.DecompressionBombError, OSError, SyntaxError) as e:
        raise ValueError("invalid image") from e
    edge = limits.max_edge
    while edge > 0:
        scaled.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        out = BytesIO()
        scaled.save(out, format=_FORMATS[mime], quality=90)
        if out.tell() <= limits.max_bytes:
            return f"data:{mime};base64," + base64.b64encode(out.getvalue()).decode(
                "ascii"
            )
        edge = max(scaled.size) * 3 // 4
    raise ValueError("image exceeds model limits")


def prepare_images(images, config) -> tuple[str, ...]:
    if not images:
        return ()
    if "image" not in config.get("input", []):
        raise ValueError("this model accepts text only")
    limits = InputLimits.model_validate(config.get("input_limits", {}))
    if len(images) > limits.max_images:
        raise ValueError("too many images")
    if sum(map(len, images)) > 48 * 1024**2:
        raise ValueError("image batch too large")
    return tuple(_prepare(uri, limits) for uri in images)


def offload_images(request, keep=2):
    """Exclude older image payloads from model input without mutating history."""
    messages = list(request.messages)
    for idx in reversed(range(len(messages))):
        message = messages[idx]
        if not message.images:
            continue
        if keep >= len(message.images):
            keep -= len(message.images)
            continue
        keep = 0
        summary = f"[{len(message.images)} earlier image(s) omitted]"
        messages[idx] = replace(
            message,
            images=(),
            content="\n".join(filter(None, [message.content, summary])),
        )
    return replace(request, messages=tuple(messages))
