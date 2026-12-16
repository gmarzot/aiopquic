"""A stream's ring buffer gives its memory back when the stream ends."""
import os

import pytest

from aiopquic._binding._transport import (
    stream_buf_create, stream_buf_destroy, stream_buf_pop_to_bytes,
    stream_buf_push,
)

MIB = 1 << 20


def _resident():
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGESIZE")


@pytest.mark.skipif(not os.path.exists("/proc/self/statm"),
                    reason="reads resident memory from /proc")
def test_freed_rings_between_live_ones_are_not_resident():
    if "libasan" in os.environ.get("LD_PRELOAD", ""):
        pytest.skip("AddressSanitizer builds keep rings on the heap")
    # glibc serves this size from the heap once one such block was freed.
    stream_buf_destroy(stream_buf_create(16 * MIB))
    data = bytes(MIB)
    rings = []
    for _ in range(64):
        rings.append(stream_buf_create(16 * MIB))
        assert stream_buf_push(rings[-1], data) == MIB
    full = _resident()
    for sb in rings[::2]:
        stream_buf_destroy(sb)
    freed = full - _resident()
    for sb in rings[1::2]:
        stream_buf_destroy(sb)
    assert freed > 24 * MIB, f"{freed >> 20} MiB of 32 returned"


@pytest.mark.parametrize("capacity", [64 * 1024, 128 * 1024, 256 * 1024, MIB])
def test_ring_wraps_at_its_capacity(capacity):
    """Sizes on both sides of the heap/mapping limit carry the same bytes."""
    sb = stream_buf_create(capacity)
    try:
        first, second = os.urandom(capacity - 100), os.urandom(capacity)
        assert stream_buf_push(sb, first) == len(first)
        assert stream_buf_pop_to_bytes(sb, capacity) == first
        assert stream_buf_push(sb, second) == capacity
        assert stream_buf_push(sb, b"x") == 0
        assert stream_buf_pop_to_bytes(sb, capacity) == second
    finally:
        stream_buf_destroy(sb)
