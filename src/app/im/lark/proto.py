"""Lark 长连接帧的 protobuf 编解码与分片重组."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import IntEnum


class FrameType(IntEnum):
    control = 0
    data = 1


@dataclass(frozen=True, slots=True)
class Frame:
    seq_id: int = 0
    log_id: int = 0
    service: int = 0
    method: int = 0
    headers: tuple[tuple[str, str], ...] = ()
    payload_encoding: str | None = None
    payload_type: str | None = None
    payload: bytes = b""
    log_id_new: str | None = None

    def header_dict(self) -> dict[str, str]:
        return {key: value for key, value in self.headers}

    def with_header(self, key: str, value: str) -> Frame:
        return replace(self, headers=(*self.headers, (key, value)))


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    chunks = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            chunks.append(byte | 0x80)
        else:
            chunks.append(byte)
            return bytes(chunks)


def _decode_varint(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(10):
        if pos >= len(data):
            raise ValueError("truncated protobuf varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7
    raise ValueError("protobuf varint is too long")


def _field_varint(field: int, value: int) -> bytes:
    return _encode_varint((field << 3) | 0) + _encode_varint(value)


def _field_bytes(field: int, value: bytes) -> bytes:
    return _encode_varint((field << 3) | 2) + _encode_varint(len(value)) + value


def _field_string(field: int, value: str) -> bytes:
    return _field_bytes(field, value.encode("utf-8"))


def _decode_string(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("protobuf string is not UTF-8") from error


def _skip_field(data: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _decode_varint(data, pos)
        return pos
    if wire_type == 1:
        if pos + 8 > len(data):
            raise ValueError("truncated protobuf fixed64")
        return pos + 8
    if wire_type == 2:
        length, pos = _decode_varint(data, pos)
        if pos + length > len(data):
            raise ValueError("truncated protobuf length-delimited field")
        return pos + length
    if wire_type == 5:
        if pos + 4 > len(data):
            raise ValueError("truncated protobuf fixed32")
        return pos + 4
    raise ValueError(f"unsupported protobuf wire type {wire_type}")


def _decode_header(data: bytes) -> tuple[str, str]:
    pos = 0
    key = ""
    value = ""
    while pos < len(data):
        tag, pos = _decode_varint(data, pos)
        field = tag >> 3
        wire = tag & 7
        if field == 1 and wire == 2:
            length, pos = _decode_varint(data, pos)
            key = _decode_string(data[pos : pos + length])
            pos += length
        elif field == 2 and wire == 2:
            length, pos = _decode_varint(data, pos)
            value = _decode_string(data[pos : pos + length])
            pos += length
        else:
            pos = _skip_field(data, pos, wire)
    return key, value


def _encode_header(key: str, value: str) -> bytes:
    return _field_string(1, key) + _field_string(2, value)


def encode_frame(frame: Frame) -> bytes:
    chunks = [
        _field_varint(1, frame.seq_id),
        _field_varint(2, frame.log_id),
        _field_varint(3, frame.service),
        _field_varint(4, frame.method),
    ]
    for key, value in frame.headers:
        chunks.append(_field_bytes(5, _encode_header(key, value)))
    if frame.payload_encoding:
        chunks.append(_field_string(6, frame.payload_encoding))
    if frame.payload_type:
        chunks.append(_field_string(7, frame.payload_type))
    if frame.payload:
        chunks.append(_field_bytes(8, frame.payload))
    if frame.log_id_new:
        chunks.append(_field_string(9, frame.log_id_new))
    return b"".join(chunks)


def decode_frame(data: bytes) -> Frame:
    pos = 0
    seq_id = 0
    log_id = 0
    service = 0
    method = 0
    headers: list[tuple[str, str]] = []
    payload_encoding: str | None = None
    payload_type: str | None = None
    payload = b""
    log_id_new: str | None = None
    expected_wire = {1: 0, 2: 0, 3: 0, 4: 0, 5: 2, 6: 2, 7: 2, 8: 2, 9: 2}
    while pos < len(data):
        tag, pos = _decode_varint(data, pos)
        field = tag >> 3
        wire = tag & 7
        if field in expected_wire and wire != expected_wire[field]:
            raise ValueError(f"unexpected wire type for protobuf field {field}")
        if field in (1, 2, 3, 4) and wire == 0:
            value, pos = _decode_varint(data, pos)
            if field == 1:
                seq_id = value
            elif field == 2:
                log_id = value
            elif field == 3:
                service = value
            else:
                method = value
        elif field == 5 and wire == 2:
            length, pos = _decode_varint(data, pos)
            if pos + length > len(data):
                raise ValueError("truncated protobuf header")
            headers.append(_decode_header(data[pos : pos + length]))
            pos += length
        elif field in (6, 7, 9) and wire == 2:
            length, pos = _decode_varint(data, pos)
            if pos + length > len(data):
                raise ValueError("truncated protobuf string")
            text = _decode_string(data[pos : pos + length])
            pos += length
            if field == 6:
                payload_encoding = text
            elif field == 7:
                payload_type = text
            else:
                log_id_new = text
        elif field == 8 and wire == 2:
            length, pos = _decode_varint(data, pos)
            if pos + length > len(data):
                raise ValueError("truncated protobuf payload")
            payload = data[pos : pos + length]
            pos += length
        else:
            pos = _skip_field(data, pos, wire)
    return Frame(
        seq_id=seq_id,
        log_id=log_id,
        service=service,
        method=method,
        headers=tuple(headers),
        payload_encoding=payload_encoding,
        payload_type=payload_type,
        payload=payload,
        log_id_new=log_id_new,
    )


@dataclass(slots=True)
class _Fragment:
    total: int
    parts: dict[int, bytes]
    size: int
    expires_at: int


def _now_ms() -> int:
    return int(time.time() * 1000)


class FragmentCache:
    def __init__(
        self,
        *,
        max_parts: int = 128,
        max_bytes: int = 1024 * 1024,
        max_pending: int = 64,
        timeout_ms: int = 30_000,
        clock: Callable[[], int] = _now_ms,
    ) -> None:
        self._max_parts = max_parts
        self._max_bytes = max_bytes
        self._max_pending = max_pending
        self._timeout_ms = timeout_ms
        self._clock = clock
        self._entries: dict[str, _Fragment] = {}

    def clear(self) -> None:
        self._entries.clear()

    def retrieve(
        self,
        message_id: str,
        total: int,
        seq: int,
        data: bytes,
    ) -> bytes | None:
        now = self._clock()
        for key, entry in list(self._entries.items()):
            if entry.expires_at <= now:
                self._entries.pop(key, None)
        if total < 1 or total > self._max_parts or seq < 0 or seq >= total:
            raise ValueError("invalid Lark frame fragment")
        if len(data) > self._max_bytes:
            raise ValueError("Lark frame fragment exceeds byte limit")
        entry = self._entries.get(message_id)
        if entry is None:
            if len(self._entries) >= self._max_pending:
                raise ValueError("Lark fragment cache is full")
            entry = _Fragment(
                total=total,
                parts={},
                size=0,
                expires_at=now + self._timeout_ms,
            )
            self._entries[message_id] = entry
        prior = entry.parts.get(seq)
        if entry.total != total or (prior is not None and prior != data):
            self._entries.pop(message_id, None)
            raise ValueError("conflicting Lark fragments")
        if prior is None:
            entry.parts[seq] = data
            entry.size += len(data)
        if entry.size > self._max_bytes:
            self._entries.pop(message_id, None)
            raise ValueError("Lark message exceeds byte limit")
        if len(entry.parts) < entry.total:
            return None
        self._entries.pop(message_id, None)
        return b"".join(entry.parts[index] for index in range(total))


__all__ = ("FragmentCache", "Frame", "FrameType", "decode_frame", "encode_frame")
