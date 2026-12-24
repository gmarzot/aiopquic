"""A peer's reset stream returns the connection flow control credit
(MAX_DATA) of the bytes that were lost, once, and only those.

The scenarios are test_reset_stream_credit's, with a small connection
window.
"""
from contextlib import asynccontextmanager

import pytest

from aiopquic.quic.configuration import QuicConfiguration

try:
    from . import test_reset_stream_credit as credit
except ImportError:
    import test_reset_stream_credit as credit

pytestmark = credit.pytestmark

WINDOW = 12288
PART, BATCH, CODE = credit.PART, credit.BATCH, credit.CODE
_until = credit._until


def _config(**kw):
    if not kw["is_client"]:
        kw.update(max_data=WINDOW, max_stream_data=WINDOW,
                  max_streams_uni=512, max_streams_bidi=512)
    return QuicConfiguration(**kw)


class DelayLink(credit.Link):
    """Keeps the client's datagrams in `held` while that is a list."""
    held = None

    def datagram_received(self, data, addr):
        if self.held is not None and addr[1] != self.server[1]:
            self.held.append(data)
        else:
            super().datagram_received(data, addr)

    def deliver(self, held):
        for data in held:
            self.transport.sendto(data, self.server)


class Stream:
    """What the server must have counted of one stream."""

    def __init__(self):
        self.parts, self.read = [], 0
        self.final = self.reliable = None

    def add(self, start, end):
        self.parts.append((start, end))
        for a, b in sorted(self.parts):
            if a > self.read:
                break
            self.read = max(self.read, b)

    @property
    def counted(self):
        if self.final is not None and self.read >= self.reliable:
            return self.final
        return self.read


def _check_limits(qlog_dir):
    """Every limit the server sent is WINDOW past what it had counted. It
    sends one once less than 3/4 of WINDOW is left, so an idle peer has
    between 3/4 and all of WINDOW. Returns the bytes counted."""
    streams, limit = {}, WINDOW
    for name, fr in credit._all_frames(qlog_dir):
        kind = fr["frame_type"]
        if name == "quic:packet_received":
            if kind == "stream":
                start = int(fr["offset"])
                streams.setdefault(fr["stream_id"], Stream()).add(
                    start, start + int(fr["raw"]["length"]))
            elif kind in ("reset_stream", "reset_stream_at"):
                s = streams.setdefault(fr["stream_id"], Stream())
                s.final = int(fr["final_size"])
                s.reliable = int(fr.get("reliable_size", 0))
        elif kind == "max_data" and int(fr["maximum"]) > limit:
            limit = int(fr["maximum"])
            assert limit - WINDOW == sum(s.counted for s in streams.values())
    total = sum(s.counted for s in streams.values())
    assert WINDOW * 3 // 4 <= limit - total <= WINDOW
    return total


@pytest.fixture
def pair(monkeypatch):
    monkeypatch.setattr(credit, "QuicConfiguration", _config)

    @asynccontextmanager
    async def _pair(qlog_dir):
        async with credit._pair(qlog_dir) as p:
            yield p
            await p.round_trip()
            counts = []

            def settled():
                counts.append((p.quic.bytes_sent, p.server._quic.bytes_received))
                return len(counts) > 20 and len(set(counts[-20:])) == 1
            assert await _until(settled)
            sent, received = counts[-1]
        assert sent == received == _check_limits(qlog_dir)
    return _pair


async def _end_our_side(p, sids):
    for s in sids:
        p.server._quic.send_stream_data(s, b"", end_stream=True)
    assert await _until(lambda: all(p.quic.stream_released(s) for s in sids))


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
@pytest.mark.parametrize("lost", ["middle", "end", "all"])
async def test_lost_bytes_return_to_the_window(tmp_path, pair, monkeypatch,
                                               lost, uni):
    monkeypatch.setattr(credit, "PART", b"p" * 250)
    size = {"middle": 750, "end": 500, "all": 250}[lost]
    missing = 0
    async with pair(tmp_path) as p:
        while missing < 3 * WINDOW:
            # Acknowledged, or found lost, nothing fills the send window.
            await p.round_trip()
            sids = await credit._lose_and_reset(p, lost, uni)
            missing += sum(size - p.server.resets[s] for s in sids)
            if not uni:
                await _end_our_side(p, sids)


@pytest.mark.asyncio
async def test_late_data_is_not_counted_again(tmp_path, pair, monkeypatch):
    """On bidirectional streams the delayed first part comes after the reset,
    and releases the part queued behind it. The last part never comes."""
    monkeypatch.setattr(credit, "Link", DelayLink)
    async with pair(tmp_path) as p:
        link = p.link
        for _ in range(10):
            await p.round_trip()
            # Without acks the client cannot tell the loss and repair it.
            link.to_client = False
            link.held = held = []
            sids = [p.open(uni=False) for _ in range(BATCH)]
            assert await p.sent(sids, len(PART))
            assert await _until(lambda: held)
            link.held = None
            before = link.forwarded
            for s in sids:
                p.quic.send_stream_data(s, PART)
            assert await p.sent(sids, 2 * len(PART))
            assert await _until(lambda: link.forwarded > before)
            link.to_server = False
            for s in sids:
                p.quic.send_stream_data(s, PART)
            assert await p.sent(sids, 3 * len(PART))
            for s in sids:
                p.quic.reset_stream(s, CODE)
            link.to_client = link.to_server = True
            assert await _until(lambda: all(s in p.server.resets for s in sids))
            link.deliver(held)
            await p.round_trip()
            await _end_our_side(p, sids)
        for _ in range(WINDOW // len(PART)):
            await p.round_trip()
    reset, late = set(), set()
    for fr in credit._frames(tmp_path, "quic:packet_received"):
        if fr["frame_type"] == "reset_stream":
            reset.add(fr["stream_id"])
        elif fr["frame_type"] == "stream" and fr["stream_id"] in reset:
            late.add(fr["stream_id"])
    assert len(late) > BATCH, "too little data came after its reset"


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
async def test_reliable_part_is_counted_once(tmp_path, pair, uni):
    """Parts of most of a packet: limits are raised between streams whose
    resets have all arrived."""
    part = b"p" * 1000
    async with pair(tmp_path) as p:
        assert await _until(p.quic.reset_stream_at_negotiated)
        p.link.to_server = False
        sids = [p.quic.get_next_available_stream_id(is_unidirectional=uni)
                for _ in range(3)]
        for n in (1, 2, 3):
            for s in sids:
                p.quic.send_stream_data(s, part)
            assert await p.sent(sids, n * len(part))
        await p.quiet()
        p.link.to_server = True
        for s in sids:
            p.quic.reset_stream(s, CODE, reliable_size=len(part))
        assert await _until(lambda: all(s in p.server.resets for s in sids))
        if not uni:
            await _end_our_side(p, sids)
