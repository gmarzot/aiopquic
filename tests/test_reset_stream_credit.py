"""A peer's reset stream returns its stream credit (MAX_STREAMS) whatever
part of it was lost, once, and not before the stream has ended.

A UDP link between client and server drops all datagrams of one direction
while that direction is closed.
"""
import asyncio
import glob
import json
import os
import time
from collections import Counter
from contextlib import asynccontextmanager

import pytest

from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived, StreamReset

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"

pytestmark = pytest.mark.skipif(
    not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)),
    reason="picoquic certs not found",
)

LIMIT = 8
BATCH = 4
PART = b"p" * 50
CODE = 0x10


async def _until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.002)
    return True


class Link(asyncio.DatagramProtocol):
    def __init__(self, server_port):
        self.server = ("127.0.0.1", server_port)
        self.client = None
        self.to_server = self.to_client = True
        self.one = False         # close to_server behind the next datagram
        # The client's datagrams passed on, and dropped.
        self.forwarded = self.dropped = 0

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if addr[1] == self.server[1]:
            if self.to_client and self.client is not None:
                self.transport.sendto(data, self.client)
            return
        self.client = addr
        if self.to_server:
            self.forwarded += 1
            self.transport.sendto(data, self.server)
            if self.one:
                self.one = self.to_server = False
        else:
            self.dropped += 1


class Recorder(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.data, self.fins = {}, set()
        self.resets = {}         # stream id -> bytes read before its reset

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            sid = event.stream_id
            self.data[sid] = self.data.get(sid, b"") + bytes(event.data)
            if event.end_stream:
                self.fins.add(sid)
        elif isinstance(event, StreamReset):
            sid = event.stream_id
            self.resets[sid] = len(self.data.get(sid, b""))


class Pair:
    """A connected client and server with `link` between them."""

    def __init__(self, client, server, link):
        self.client, self.server, self.link = client, server, link
        self.quic = client._quic

    def open(self, *, uni=True, fin=False):
        sid = self.quic.get_next_available_stream_id(is_unidirectional=uni)
        # Priority 0: a lost packet of a deleted stream cannot hold it back.
        self.quic.send_stream_data(sid, PART, end_stream=fin, priority=0)
        return sid

    async def sent(self, sids, size):
        """`size` bytes of each stream are in packets."""
        return await _until(lambda: all(
            self.quic.tx_sent_bytes(s) >= size for s in sids))

    async def quiet(self):
        """The server closed off and the client's probes backed off: the
        next thing written goes before the next probe."""
        probes = self.link.dropped + 4
        assert await _until(lambda: self.link.dropped >= probes)

    async def round_trip(self):
        """The server has handled, and answered, all that reached it."""
        sid = self.open(fin=True)
        assert await _until(lambda: sid in self.server.fins)
        assert await _until(lambda: self.quic.stream_released(sid))


@asynccontextmanager
async def _pair(qlog_dir):
    servers = []

    def protocol(*args, **kwargs):
        servers.append(Recorder(*args, **kwargs))
        return servers[-1]

    cfg = QuicConfiguration(
        is_client=False, alpn_protocols=["hq-interop"], qlog_dir=str(qlog_dir),
        max_streams_uni=LIMIT, max_streams_bidi=LIMIT)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    port = next_port()
    listener = await serve("127.0.0.1", port, configuration=cfg,
                           create_protocol=protocol)
    transport, link = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Link(port), local_addr=("127.0.0.1", 0))
    try:
        async with connect(
                "127.0.0.1", transport.get_extra_info("sockname")[1],
                create_protocol=Recorder,
                configuration=QuicConfiguration(
                    is_client=True, alpn_protocols=["hq-interop"],
                    server_name=SNI, cafile=CA_FILE,
                    congestion_control_algorithm="newreno")) as client:
            assert await _until(lambda: servers)
            yield Pair(client, servers[0], link)
    finally:
        listener.close()
        transport.close()


def _all_frames(qlog_dir):
    """The server qlog's frames, in order, as (event name, frame)."""
    paths = glob.glob(os.path.join(str(qlog_dir), "*.qlog"))
    assert len(paths) == 1, paths
    with open(paths[0]) as f:
        events = json.load(f)["traces"][0]["events"]
    return [(ev["name"], fr) for ev in events
            if ev["name"] in ("quic:packet_sent", "quic:packet_received")
            for fr in ev["data"].get("frames") or []]


def _frames(qlog_dir, name):
    return [fr for ev, fr in _all_frames(qlog_dir) if ev == name]


def _advertised(qlog_dir, uni):
    """The highest stream limit the server sent."""
    kind = "unidirectional" if uni else "bidirectional"
    return max([LIMIT] + [
        int(fr["maximum"]) for fr in _frames(qlog_dir, "quic:packet_sent")
        if fr["frame_type"] == "max_streams" and fr["stream_type"] == kind])


def _earned(finished):
    """The limit picoquic advertises after `finished` streams: raised by
    LIMIT each time fewer than half of LIMIT remain unfinished."""
    limit = LIMIT
    while 2 * finished + LIMIT > 2 * limit:
        limit += LIMIT
    return limit


async def _lose_and_reset(p, lost, uni):
    """BATCH streams that lose the `lost` part, then are reset."""
    link, quic = p.link, p.quic
    head = lost != "all"
    link.to_server = head
    sids = [p.open(uni=uni) for _ in range(BATCH)]
    assert await p.sent(sids, len(PART)), "streams blocked by the stream limit"
    if head:
        assert await _until(lambda: all(
            p.server.data.get(s) == PART for s in sids))
        # Without acks the client cannot tell the loss and repair it.
        link.to_client = link.to_server = False
        for s in sids:
            quic.send_stream_data(s, PART)
        assert await p.sent(sids, 2 * len(PART))
        if lost == "middle":
            before = link.forwarded
            link.to_server = True
            for s in sids:
                quic.send_stream_data(s, PART)
            assert await p.sent(sids, 3 * len(PART))
            assert await _until(lambda: link.forwarded > before)
    for s in sids:
        quic.reset_stream(s, CODE)
    link.to_client = link.to_server = True
    assert await _until(lambda: all(
        s in p.server.resets for s in sids)), "resets not delivered"
    return sids


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
@pytest.mark.parametrize("lost", ["middle", "end", "all"])
async def test_lost_bytes_do_not_keep_the_credit(tmp_path, lost, uni):
    finished = short = 0
    read = 0 if lost == "all" else len(PART)
    async with _pair(tmp_path) as p:
        # A probe may repair some of the streams before their reset.
        while short <= LIMIT and finished < 20 * LIMIT:
            sids = await _lose_and_reset(p, lost, uni)
            if not uni:
                for s in sids:
                    p.server._quic.send_stream_data(s, b"", end_stream=True)
                assert await _until(lambda: all(
                    p.quic.stream_released(s) for s in sids))
            finished += BATCH
            short += sum(p.server.resets[s] == read for s in sids)
        await p.round_trip()
        finished += uni
    assert short > LIMIT
    assert _advertised(tmp_path, uni) == _earned(finished)


@pytest.mark.asyncio
async def test_bidi_credit_waits_for_our_side(tmp_path):
    async with _pair(tmp_path) as p:
        sids = (await _lose_and_reset(p, "all", False)
                + await _lose_and_reset(p, "end", False))
        assert len(sids) == LIMIT
        sid = p.open(uni=False, fin=True)
        await p.round_trip()
        assert p.quic.tx_sent_bytes(sid) == 0, "the limit was raised early"
        for s in sids:
            p.server._quic.send_stream_data(s, b"", end_stream=True)
        assert await _until(lambda: sid in p.server.fins)
    assert _advertised(tmp_path, False) == _earned(LIMIT)


async def _reliable_resets(qlog_dir, uni):
    """LIMIT streams whose reliable resets arrive before their data. On
    bidirectional streams our side ends in between; None if the one
    datagram let through for that did not hold every reset."""
    async with _pair(qlog_dir) as p:
        link = p.link
        assert await _until(p.quic.reset_stream_at_negotiated)
        link.to_server = False
        sids = [p.open(uni=uni) for _ in range(LIMIT)]
        # In frames of their own, the last parts are not sent again.
        for n in (1, 2):
            assert await p.sent(sids, n * len(PART))
            for s in sids:
                p.quic.send_stream_data(s, PART)
        assert await p.sent(sids, 3 * len(PART))
        await p.quiet()
        link.to_server, link.one = True, not uni
        for s in sids:
            p.quic.reset_stream(s, CODE, reliable_size=len(PART))
        if not uni:
            assert await _until(lambda: not link.one)
            for s in sids:
                p.server._quic.send_stream_data(s, b"", end_stream=True)
            if not await _until(lambda: p.client.fins >= set(sids), 1.0):
                return None
            link.to_server = True
        assert await _until(lambda: all(s in p.server.resets for s in sids))
        sid = p.open(uni=uni, fin=True)
        assert await _until(lambda: sid in p.server.fins)
    return sids


def _early_resets(qlog_dir, uni, sids):
    """Streams whose reset (on bidirectional streams, our FIN too) came
    before their data; the limit must not have counted them by then."""
    reset, read, early = set(), set(), 0
    for name, fr in _all_frames(qlog_dir):
        kind, stream = fr["frame_type"], fr.get("stream_id")
        if name == "quic:packet_received":
            if kind == "reset_stream_at":
                reset.add(stream)
            elif kind == "stream" and stream in sids:
                read.add(stream)
            if uni:
                early = max(early, len(reset - read))
        elif kind == "stream" and stream in reset - read:
            early += 1
        elif kind == "max_streams":
            assert int(fr["maximum"]) <= _earned(len(reset & read))
            break
    return early


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
async def test_reliable_reset_credit_waits_for_the_reliable_part(tmp_path, uni):
    early = 0
    for attempt in range(10):
        qlog_dir = tmp_path / str(attempt)
        qlog_dir.mkdir()
        sids = await _reliable_resets(qlog_dir, uni)
        if sids is None:
            continue
        early = _early_resets(qlog_dir, uni, sids)
        assert _advertised(qlog_dir, uni) == _earned(LIMIT + uni)
        # A probe can carry the data ahead of the resets.
        if early > LIMIT // 2:
            break
    assert early > LIMIT // 2, "the resets never came first"


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
async def test_fin_then_reset_counts_once(tmp_path, uni):
    total = 0
    async with _pair(tmp_path) as p:
        for _ in range(3 * LIMIT // BATCH):
            sids = [p.open(uni=uni) for _ in range(BATCH)]
            assert await p.sent(sids, len(PART))
            # Unacknowledged, a finished stream can still be reset.
            p.link.to_client = False
            for s in sids:
                p.quic.send_stream_data(s, PART, end_stream=True)
            assert await _until(lambda: all(s in p.server.fins for s in sids))
            for s in sids:
                p.quic.reset_stream(s, CODE)
            before = p.link.forwarded
            assert await _until(lambda: p.link.forwarded > before)
            p.link.to_client = True
            if not uni:
                for s in sids:
                    p.server._quic.send_stream_data(s, b"", end_stream=True)
            assert await _until(lambda: all(
                p.quic.stream_released(s) for s in sids))
            total += BATCH
        await p.round_trip()
        total += uni
    resets = {fr["stream_id"] for fr in _frames(tmp_path, "quic:packet_received")
              if fr["frame_type"] == "reset_stream"}
    assert len(resets) > LIMIT
    assert _advertised(tmp_path, uni) == _earned(total)


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
async def test_repeated_reset_counts_once(tmp_path, uni):
    async with _pair(tmp_path) as p:
        sids = [p.open(uni=uni) for _ in range(BATCH)]
        assert await _until(lambda: all(
            p.server.data.get(s) == PART for s in sids))
        await p.round_trip()
        # Unacknowledged, the resets are sent again.
        p.link.to_client = False
        for s in sids:
            p.quic.reset_stream(s, CODE)
        assert await _until(lambda: all(s in p.server.resets for s in sids))
        before = p.link.forwarded
        assert await _until(lambda: p.link.forwarded >= before + 4)
        p.link.to_client = True
        if not uni:
            for s in sids:
                p.server._quic.send_stream_data(s, b"", end_stream=True)
        assert await _until(lambda: all(
            p.quic.stream_released(s) for s in sids))
        await p.round_trip()
    got = Counter(fr["stream_id"] for fr in _frames(tmp_path, "quic:packet_received")
                  if fr["frame_type"] == "reset_stream")
    assert max(got.values()) > 1, got
    assert _advertised(tmp_path, uni) == _earned(BATCH + 2 * uni)
