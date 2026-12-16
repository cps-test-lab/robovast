# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""The CBOR reader: each item kind of the subset it reads, and what it refuses by name."""

import struct

import numpy as np
import pytest

from robovast_decode.cbor import CborError, decode


def _f64(x: float) -> bytes:
    return b"\xfb" + struct.pack(">d", x)


@pytest.mark.parametrize("data,expected", [
    (b"\x00", 0),
    (b"\x17", 23),
    (b"\x18\x18", 24),
    (b"\x19\x01\x00", 256),
    (b"\x1a\x00\x01\x00\x00", 65536),
    (b"\x1b\x00\x00\x00\x01\x00\x00\x00\x00", 2 ** 32),
    (b"\x20", -1),
    (b"\x38\x63", -100),
    (b"\x3b\x7f\xff\xff\xff\xff\xff\xff\xff", -2 ** 63),
    (_f64(-0.25), -0.25),
    (b"\x63abc", "abc"),
    (b"\x62\xc3\xa4", "ä"),
    (b"\x42\x01\x02", b"\x01\x02"),
    (b"\x83\x01\x02\x03", [1, 2, 3]),
    (b"\x80", []),
    (b"\xa2\x61a\x01\x61b\x80", {"a": 1, "b": []}),
    (b"\xf4", False),
    (b"\xf5", True),
    (b"\xf6", None),
])
def test_every_plain_item_of_the_subset_reads(data, expected):
    assert decode(data) == expected


def test_a_typed_array_reads_as_its_dtype():
    ints = np.array([-3, 0, 2 ** 40], dtype="<i8")
    got = decode(b"\xd8\x4f\x58\x18" + ints.tobytes())
    assert got.dtype == np.int64 and got.tolist() == ints.tolist()
    floats = np.array([0.5, -1.0], dtype="<f8")
    got = decode(b"\xd8\x56\x50" + floats.tobytes())
    assert got.dtype == np.float64 and got.tolist() == [0.5, -1.0]
    assert decode(b"\xd8\x4f\x40").shape == (0,)


def test_a_multi_dimensional_array_reads_row_major():
    flat = np.arange(6, dtype="<i8")
    data = b"\xd8\x28\x82\x82\x02\x03\xd8\x4f\x58\x30" + flat.tobytes()
    got = decode(data)
    assert got.shape == (2, 3) and got[1].tolist() == [3, 4, 5]


def test_a_multi_dimensional_array_whose_dimensions_disagree_is_refused():
    flat = np.arange(6, dtype="<i8")
    with pytest.raises(CborError, match=r"dimensions \[2, 2\] around 6 values"):
        decode(b"\xd8\x28\x82\x82\x02\x02\xd8\x4f\x58\x30" + flat.tobytes())


@pytest.mark.parametrize("data,named", [
    (b"\x9f\x01\xff", "indefinite-length array"),
    (b"\x5f\x41\x00\xff", "indefinite-length byte string"),
    (b"\xbf\xff", "indefinite-length map"),
    (b"\xd8\x55\x44\x00\x00\x00\x00", "CBOR tag 85"),
    (b"\xc1\x00", "CBOR tag 1"),
    (b"\xfa\x3f\x80\x00\x00", "single-precision float"),
    (b"\xf9\x3c\x00", "half-precision float"),
    (b"\xf7", "simple value 23"),
    (b"\x1c", "reserved additional information 28"),
    (b"\xd8\x4f\x43\x00\x00\x00", "not a whole number of 8-byte values"),
    (b"\xd8\x4f\x01", "around a unsigned integer"),
    (b"\x62a", "ends 1 bytes past"),
    (b"\x01\x02", "1 bytes follow the item"),
])
def test_what_is_outside_the_subset_is_refused_by_name(data, named):
    with pytest.raises(CborError, match=named):
        decode(data)


def test_micro_units_divided_by_a_million_give_the_six_decimal_double():
    """A value held as ``k`` micro-units is ``k / 10**6``: division is correctly rounded, so it
    gives the double nearest the six-decimal value -- what ``round(x, 6)`` gives. Multiplying by
    ``1e-6`` does not."""
    k = np.array([1, 123456, -999999, 2_147_483_648, 7, 5], dtype="<i8")
    got = decode(b"\xd8\x4f\x58\x30" + k.tobytes()) / 10 ** 6
    assert got.tolist() == [round(int(v) / 10 ** 6, 6) for v in k]
    assert got.tolist() == [0.000001, 0.123456, -0.999999, 2147.483648, 0.000007, 0.000005]
    five = int(k[-1])
    assert five * 1e-6 != 0.000005
    assert five / 10 ** 6 == 0.000005
