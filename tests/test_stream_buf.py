"""A stream's ring buffer gives its memory back when the stream ends."""
import os

import pytest

from aiopquic._binding._transport import (
    stream_buf_create, stream_buf_destroy, stream_buf_free,
    stream_buf_pop_to_bytes, stream_buf_push, stream_buf_set_fin,
    stream_buf_stats, stream_buf_used,
)

MIB = 1 << 20


def _resident():
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGESIZE")


@pytest.mark.skipif(not os.path.exists("/proc/self/statm"),
                    reason="reads resident memory from /proc")
def test_memory_follows_the_rings_in_use():
    """Freed rings below a live one are not resident, but for a few kept."""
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
    for sb in rings[:-1]:
        stream_buf_destroy(sb)
    freed = full - _resident()
    stream_buf_destroy(rings[-1])
    assert freed > 44 * MIB, f"{freed >> 20} MiB of 63 returned"


def test_a_reused_ring_starts_empty():
    sb = stream_buf_create(MIB)
    assert stream_buf_push(sb, b"a" * 5000) == 5000
    stream_buf_set_fin(sb)
    stream_buf_destroy(sb)
    sb = stream_buf_create(MIB)
    try:
        assert stream_buf_used(sb) == 0 and stream_buf_free(sb) == MIB
        assert stream_buf_stats(sb)[:2] == (0, 0)
        assert stream_buf_pop_to_bytes(sb, 100) == b""
        assert stream_buf_push(sb, b"b" * 10) == 10
        assert stream_buf_pop_to_bytes(sb, 100) == b"b" * 10
    finally:
        stream_buf_destroy(sb)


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
