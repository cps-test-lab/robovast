# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""A reader of the CBOR (RFC 8949) a simulator's channel of message encoding ``cbor`` carries.

It reads the subset such a channel is written in: maps, arrays, text and byte strings, unsigned
and negative integers, float64, ``true``/``false``/``null``, and numeric data as RFC 8746 typed
arrays -- little-endian int64 (tag 79) and float64 (tag 86), and the row-major multi-dimensional
array around one (tag 40). A typed array comes back as a ``numpy`` array of its dtype and shape.

Anything else is refused by name rather than guessed at: an indefinite length, a half or single
precision float, a tag outside the subset. A message such a channel carries never holds one, so
meeting one means the bytes are not what the channel says they are.
"""

from __future__ import annotations

import struct
from typing import Any

import numpy as np

#: The RFC 8746 typed arrays read, by tag: little-endian int64 and float64.
TYPED_ARRAYS = {79: np.dtype("<i8"), 86: np.dtype("<f8")}

#: RFC 8746's row-major multi-dimensional array: ``[dimensions, typed array]``.
MULTI_DIM_TAG = 40

_MAJOR = {0: "unsigned integer", 1: "negative integer", 2: "byte string", 3: "text string",
          4: "array", 5: "map", 6: "tag", 7: "simple value or float"}


class CborError(ValueError):
    """Bytes that are not a CBOR item of the subset this reader reads (see the message)."""


class _Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes) -> None:
        self.data = memoryview(data)
        self.pos = 0

    def take(self, n: int) -> memoryview:
        if self.pos + n > len(self.data):
            raise CborError(f"the item ends {self.pos + n - len(self.data)} bytes past the data")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def head(self) -> tuple:
        first = self.take(1)[0]
        major, info = first >> 5, first & 0x1F
        if info < 24:
            return major, info
        if info == 24:
            return major, self.take(1)[0]
        if info == 25:
            return major, struct.unpack(">H", self.take(2))[0]
        if info == 26:
            return major, struct.unpack(">I", self.take(4))[0]
        if info == 27:
            return major, struct.unpack(">Q", self.take(8))[0]
        if info == 31:
            raise CborError(f"an indefinite-length {_MAJOR[major]} is not read; "
                            "only definite lengths are")
        raise CborError(f"a {_MAJOR[major]} with reserved additional information {info}")


def _item(r: _Reader) -> Any:
    first = r.data[r.pos] if r.pos < len(r.data) else None
    if first == 0xFB:
        r.pos += 1
        return struct.unpack(">d", r.take(8))[0]
    if first in (0xF9, 0xFA):
        raise CborError(f"a {'half' if first == 0xF9 else 'single'}-precision float is not read; "
                        "only float64 is")
    major, value = r.head()
    if major == 0:
        return value
    if major == 1:
        return -1 - value
    if major == 2:
        return bytes(r.take(value))
    if major == 3:
        return bytes(r.take(value)).decode("utf-8")
    if major == 4:
        return [_item(r) for _ in range(value)]
    if major == 5:
        out = {}
        for _ in range(value):
            key = _item(r)
            out[key] = _item(r)
        return out
    if major == 6:
        return _tagged(value, r)
    if value in (20, 21):
        return value == 21
    if value == 22:
        return None
    raise CborError(f"the simple value {value} is not read")


def _tagged(tag: int, r: _Reader) -> Any:
    dtype = TYPED_ARRAYS.get(tag)
    if dtype is not None:
        major, n = r.head()
        if major != 2:
            raise CborError(f"typed-array tag {tag} around a {_MAJOR[major]}, not a byte string")
        if n % dtype.itemsize:
            raise CborError(f"typed-array tag {tag} around {n} bytes, not a whole number of "
                            f"{dtype.itemsize}-byte values")
        return np.frombuffer(r.take(n), dtype=dtype).copy()
    if tag == MULTI_DIM_TAG:
        pair = _item(r)
        if (not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], list)
                or not isinstance(pair[1], np.ndarray)):
            raise CborError("tag 40 around something other than [dimensions, typed array]")
        dims, flat = pair
        if int(np.prod(dims, dtype=np.int64)) != flat.size:
            raise CborError(f"tag 40 with dimensions {dims} around {flat.size} values")
        return flat.reshape([int(d) for d in dims])
    raise CborError(f"CBOR tag {tag} is not read; only typed arrays "
                    f"{sorted(TYPED_ARRAYS)} and tag {MULTI_DIM_TAG} are")


def decode(data: bytes) -> Any:
    """The one CBOR item *data* holds, as plain values and ``numpy`` arrays."""
    r = _Reader(bytes(data))
    value = _item(r)
    if r.pos != len(r.data):
        raise CborError(f"{len(r.data) - r.pos} bytes follow the item")
    return value


__all__ = ["CborError", "MULTI_DIM_TAG", "TYPED_ARRAYS", "decode"]
