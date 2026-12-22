"""A writer parked in send_stream_data_drained on a full stream ring is woken
once its write fits, not at every pull from the ring: the worker's rule on
real stream rings, then over raw QUIC and WebTransport connections."""
import asyncio
import os

import pytest

from aiopquic._binding._transport import (
    TransportContext, _tx_drain_take, stream_buf_free, stream_buf_pop_to_bytes,
    stream_buf_set_fin, stream_buf_used, stream_ctx_create, stream_ctx_destroy,
    stream_ctx_ensure_tx, stream_ctx_get_tx, stream_ctx_send_data,
)
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportError, connect_webtransport, serve_webtransport)
from aiopquic.exceptions import StreamRingFull
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import (
    StreamDataReceived, WebTransportNewStream, WebTransportStreamDataReceived)

try:
    from .test_stream_chain import (
        _check_chain_order, _client_cfg, _first_sends, _sender_log)
    from ._ports import next_port
except ImportError:      # loaded bare, outside the package
    from test_stream_chain import (
        _check_chain_order, _client_cfg, _first_sends, _sender_log)
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"
ALPN = "hq-interop"

NEXT, FULL = 1, 2   # AIOPQUIC_TX_DRAIN_NEXT, AIOPQUIC_TX_DRAIN_FULL


# --- The worker's rule on a stream ring, no connection ----------------------

CAP = 64 * 1024
PULL = 1200
NEED = 16 * 1024


@pytest.fixture
def ring():
    """A TransportContext for its arm calls and a stream with a full ring."""
    t = TransportContext()
    sc = stream_ctx_create()
    stream_ctx_ensure_tx(sc, CAP)
    tx = stream_ctx_get_tx(sc)
    assert stream_ctx_send_data(sc, bytes(CAP), CAP, False) == 1
    yield t, sc, tx
    # Bytes left at the free would count as discarded in the process-wide
    # TX totals, which these pushes never added to.
    stream_buf_pop_to_bytes(tx, CAP)
    stream_ctx_destroy(sc)


def pending(t, sc):
    return t.stream_counters(sc)["tx_drain_pending_now"]


def full_send(sc, n=NEED):
    """A send the full ring refuses; it arms the drain wake itself."""
    assert stream_ctx_send_data(sc, bytes(n), CAP, False) == 0


def test_need_fires_at_the_first_pull_with_room(ring):
    t, sc, tx = ring
    full_send(sc)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEED
    while True:
        stream_buf_pop_to_bytes(tx, PULL)
        fired = _tx_drain_take(sc)
        if fired:
            break
        assert stream_buf_free(tx) < NEED
        assert pending(t, sc) == NEED, "a need not met stays armed"
    assert fired == NEED
    assert NEED <= stream_buf_free(tx) < NEED + PULL
    assert pending(t, sc) == 0


@pytest.mark.parametrize("arm, fires", [("pending", NEXT), ("full_send", FULL)])
def test_other_arms_fire_on_the_next_pull(ring, arm, fires):
    t, sc, tx = ring
    if arm == "pending":
        t.set_tx_data_drain_pending(sc)
    else:
        full_send(sc)
    stream_buf_pop_to_bytes(tx, 1)
    assert _tx_drain_take(sc) == fires
    assert _tx_drain_take(sc) == 0


@pytest.mark.parametrize("need", [CAP, CAP + 1, 2 * CAP, 0xFFFFFFFF])
def test_need_beyond_the_ring_fires_when_it_empties(ring, need):
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, need)
    assert pending(t, sc) == CAP
    while stream_buf_used(tx) > PULL:
        stream_buf_pop_to_bytes(tx, PULL)
        assert _tx_drain_take(sc) == 0
    stream_buf_pop_to_bytes(tx, PULL)
    assert stream_buf_used(tx) == 0
    assert _tx_drain_take(sc) == CAP


def test_empty_ring_fires_whatever_the_need(ring):
    t, sc, tx = ring
    stream_buf_pop_to_bytes(tx, CAP)
    t.set_tx_data_drain_need(sc, CAP)
    # A pull of nothing from the empty ring.
    assert _tx_drain_take(sc) == CAP


def test_queued_fin_fires(ring):
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, NEED)
    assert _tx_drain_take(sc) == 0
    stream_buf_set_fin(tx)
    assert _tx_drain_take(sc) == NEED


def test_held_reset_fires(ring):
    """A RESET_STREAM_AT holding the tail back: the ring may never free the
    need."""
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, NEED)
    assert _tx_drain_take(sc, reset_pending=0) == 0
    assert _tx_drain_take(sc, reset_pending=1) == NEED


def test_tiny_need_is_the_next_pull(ring):
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, 1)
    assert pending(t, sc) == NEXT


def test_need_replaces_a_full_sends_arm(ring):
    t, sc, tx = ring
    full_send(sc)
    assert pending(t, sc) == FULL
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEED


def test_next_pull_arm_is_kept(ring):
    """set_tx_data_drain_pending keeps "next pull" whatever arms follow."""
    t, sc, tx = ring
    t.set_tx_data_drain_pending(sc)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEXT
    full_send(sc)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEXT
    stream_buf_pop_to_bytes(tx, 1)
    assert _tx_drain_take(sc) == NEXT


def test_later_arms_replace_a_need(ring):
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, NEED)
    full_send(sc)
    assert pending(t, sc) == FULL
    t.set_tx_data_drain_need(sc, NEED)
    t.set_tx_data_drain_pending(sc)
    assert pending(t, sc) == NEXT


def test_smaller_need_holds(ring):
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, 4 * NEED)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEED
    t.set_tx_data_drain_need(sc, 4 * NEED)
    assert pending(t, sc) == NEED


def test_need_without_a_ring_is_a_no_op():
    t = TransportContext()
    sc = stream_ctx_create()
    try:
        t.set_tx_data_drain_need(sc, NEED)
        t.set_tx_data_drain_need(0, NEED)
        assert pending(t, sc) == 0
    finally:
        stream_ctx_destroy(sc)


# --- Over connections ---------------------------------------------------------

needs_certs = pytest.mark.skipif(not os.path.exists(CA_FILE),
                                 reason="picoquic certs not found")
RING = 256 * 1024


def _blocks(tag, n, size):
    return [bytes([(tag * 64 + i) % 251 + 1]) * size for i in range(n)]


def _count_parks(conn):
    """Counts the sends a full stream ring refused, by stream."""
    parks = {}
    send = conn.send_stream_data

    def counted(sid, *args, **kwargs):
        try:
            return send(sid, *args, **kwargs)
        except StreamRingFull:
            parks[sid] = parks.get(sid, 0) + 1
            raise
    conn.send_stream_data = counted
    return parks


class _Pair:
    """A client to a server that collects every stream it receives."""

    def __init__(self, server_cfg=None, client_cfg=None, ring=RING):
        self.got, self.fins = {}, set()
        self.done = asyncio.Event()
        self.server_cfg = server_cfg
        self.client_cfg = client_cfg
        self.ring = ring

    def _received(self, sid, data, end_stream):
        self.got.setdefault(sid, bytearray()).extend(data)
        if end_stream:
            self.fins.add(sid)
            self.done.set()

    async def wait_fins(self, n):
        async def ended():
            while len(self.fins) < n:
                self.done.clear()
                await self.done.wait()
        await asyncio.wait_for(ended(), 30)

    async def __aexit__(self, *exc):
        try:
            await self.client_cm.__aexit__(*exc)
        finally:
            self.server.close()


class _Raw(_Pair):
    async def __aenter__(self):
        pair = self

        class Sink(QuicConnectionProtocol):
            def quic_event_received(self, event):
                if isinstance(event, StreamDataReceived):
                    pair._received(event.stream_id, event.data,
                                   event.end_stream)

        port = next_port()
        cfg = self.server_cfg or QuicConfiguration(
            is_client=False, alpn_protocols=[ALPN])
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
        self.server = await serve("127.0.0.1", port, configuration=cfg,
                                  create_protocol=Sink)
        ccfg = self.client_cfg or QuicConfiguration(
            is_client=True, alpn_protocols=[ALPN], server_name=SNI,
            cafile=CA_FILE)
        ccfg.stream_ring_cap = self.ring
        self.client_cm = connect("127.0.0.1", port, configuration=ccfg)
        self.conn = (await self.client_cm.__aenter__())._quic
        return self

    async def stream(self, priority=None):
        sid = self.conn.get_next_available_stream_id(is_unidirectional=True)
        if priority is not None:
            assert self.conn.set_stream_priority(sid, priority) == 0
        return sid

    def sc(self, sid):
        return self.conn._stream_ctxs.get(sid, 0)


class _Wt(_Pair):
    async def __aenter__(self):
        async def read(session, sid):
            async for ev in session.receive_stream_data(sid):
                if isinstance(ev, WebTransportStreamDataReceived):
                    self._received(sid, ev.data, ev.end_stream)
                    if ev.end_stream:
                        return

        async def handler(session):
            async for ev in session.events():
                if isinstance(ev, WebTransportNewStream):
                    asyncio.create_task(read(session, ev.stream_id))

        port = next_port()
        self.server = await serve_webtransport(
            "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
            key_file=KEY_FILE, configuration=self.server_cfg)
        self.client_cm = connect_webtransport(
            "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
            configuration=self.client_cfg)
        self.conn = await self.client_cm.__aenter__()
        self.conn.stream_ring_cap = self.ring
        return self

    async def stream(self, priority=None):
        return await self.conn.create_stream(bidir=False, priority=priority)

    def sc(self, sid):
        return self.conn._stream_tx_ctxs.get(sid, 0)


STACKS = {"raw": _Raw, "wt": _Wt}


def _check_blocks(data, blocks):
    """The stream carries each block whole, in any order of writers."""
    sizes = sorted({len(b) for b in blocks})
    assert len(data) == sum(len(b) for b in blocks)
    got, at = [], 0
    while at < len(data):
        for size in sizes:
            piece = bytes(data[at:at + size])
            if piece in blocks and piece not in got:
                break
        else:
            raise AssertionError(f"no whole block at offset {at}")
        got.append(piece)
        at += size
    assert sorted(got) == sorted(blocks)


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_at_most_two_wakes_per_parked_write(kind):
    """A writer that keeps the ring full is woken once per write, twice
    when the worker takes the full send's own next-pull arm before the
    need replaces it; not at each of the ~50 pulls a write's room takes."""
    async with STACKS[kind]() as s:
        sid = await s.stream()
        parks = _count_parks(s.conn)
        blocks = _blocks(1, 64, RING // 4)
        for b in blocks:
            await s.conn.send_stream_data_drained(sid, b)
        fires = s.conn._transport.stream_counters(s.sc(sid))["drain_fires"]
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)
        assert bytes(s.got[sid]) == b"".join(blocks)
        n = parks.get(sid, 0)
        assert n >= 16, parks
        assert fires <= 2 * n, (fires, n)


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_write_of_a_whole_ring(kind):
    """A write as large as the ring fits only once it empties."""
    async with STACKS[kind]() as s:
        sid = await s.stream()
        parks = _count_parks(s.conn)
        blocks = _blocks(2, 8, RING)
        for b in blocks:
            await asyncio.wait_for(
                s.conn.send_stream_data_drained(sid, b), 10)
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)
        assert bytes(s.got[sid]) == b"".join(blocks)
        assert parks.get(sid, 0) >= 4, parks


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_writers_with_different_needs_and_two_streams(kind):
    """Three writers of different sizes on one stream and one on another:
    every write lands whole, each stream's wakes stay its own, and neither
    stream waits for the other at a round robin level."""
    async with STACKS[kind]() as s:
        a = await s.stream(priority=8)
        b = await s.stream(priority=8)
        parks = _count_parks(s.conn)
        sizes = (40 * 1024, 100 * 1024, RING // 2 + 4096)
        mine = {(a, n): _blocks(n, 12, size) for n, size in enumerate(sizes)}
        mine[(b, 3)] = _blocks(3, 24, RING // 2 + 4096)
        written = {a: 0, b: 0}
        ended = []
        fires = {}

        async def writer(sid, blocks):
            for blk in blocks:
                await s.conn.send_stream_data_drained(sid, blk)
                written[sid] += len(blk)

        async def stream_writers(sid):
            await asyncio.gather(*(writer(sid, blocks)
                                   for (k, _), blocks in mine.items() if k == sid))
            fires[sid] = s.conn._transport.stream_counters(
                s.sc(sid))["drain_fires"]
            ended.append((sid, dict(written)))
            await s.conn.send_stream_data_drained(sid, b"", end_stream=True)

        await asyncio.wait_for(asyncio.gather(stream_writers(a),
                                              stream_writers(b)), 60)
        await s.wait_fins(2)
        for sid in (a, b):
            _check_blocks(s.got[sid], [blk for (k, _), blocks in mine.items()
                                       if k == sid for blk in blocks])
            n = parks.get(sid, 0)
            assert n > 0 and fires[sid] <= 2 * n + 3, (sid, fires, parks)
        total = {sid: sum(len(blk) for (k, _), blocks in mine.items()
                          if k == sid for blk in blocks) for sid in (a, b)}
        first, at_end = ended[0]
        other = b if first == a else a
        assert at_end[other] >= total[other] // 4, (ended, total)


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_early_wakes_fall_back_to_a_rearm(kind):
    """Next-pull arms on a parked stream wake its writer short of its write;
    the writer re-arms its need and every write still lands whole."""
    async with STACKS[kind]() as s:
        sid = await s.stream()
        blocks = _blocks(4, 32, RING // 2)
        stop = asyncio.Event()

        async def poke():
            while not stop.is_set():
                s.conn.set_tx_data_drain_pending(sid)
                await asyncio.sleep(0)

        poker = asyncio.create_task(poke())
        try:
            for blk in blocks:
                await asyncio.wait_for(
                    s.conn.send_stream_data_drained(sid, blk), 10)
        finally:
            stop.set()
            await poker
        counters = s.conn._transport.stream_counters(s.sc(sid))
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)
        assert bytes(s.got[sid]) == b"".join(blocks)
        assert counters["drain_fires"] > len(blocks), counters


# A chain's later stream sends only once the earlier one ends, as long as
# the earlier one's ring never runs empty under its writer. The receiver's
# small window ties the drain to the event loop that also runs the writer.
CHAIN_PART = 128 * 1024
CHAIN_PARTS = 24
CHAIN_TAIL = 64 * 1024


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_chain_keeps_order_under_need_wakes(tmp_path, kind):
    qlog_dir = str(tmp_path)
    if kind == "raw":
        server_cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                                       max_stream_data=32 * 1024)
        client_cfg = _client_cfg(ALPN, qlog_dir)
    else:
        server_cfg = QuicConfiguration(is_client=False,
                                       max_stream_data=32 * 1024)
        client_cfg = _client_cfg("h3", qlog_dir)
    parts = _blocks(5, CHAIN_PARTS, CHAIN_PART)
    with _sender_log():
        async with STACKS[kind](server_cfg, client_cfg, 4 * CHAIN_PART) as s:
            if kind == "raw":
                head = s.conn.get_next_available_stream_id(is_unidirectional=True)
                s.conn.send_stream_data(head, parts[0], priority=8, chain=1,
                                        order=0)
                tail = s.conn.get_next_available_stream_id(is_unidirectional=True)
                s.conn.send_stream_data(tail, bytes(CHAIN_TAIL), end_stream=True,
                                        priority=8, chain=1, order=1)
            else:
                head = await s.conn.create_stream(
                    bidir=False, initial=parts[0], priority=8, chain=1, order=0)
                tail = await s.conn.create_stream(
                    bidir=False, initial=bytes(CHAIN_TAIL), end_stream=True,
                    priority=8, chain=1, order=1)
            parks = _count_parks(s.conn)
            for p in parts[1:]:
                await asyncio.wait_for(
                    s.conn.send_stream_data_drained(head, p), 10)
            await s.conn.send_stream_data_drained(head, b"", end_stream=True)
            await s.wait_fins(2)
            assert bytes(s.got[head]) == b"".join(parts)
            assert parks.get(head, 0) > 0, parks
    sends = await _first_sends(qlog_dir, [head, tail],
                               size={head: CHAIN_PART * CHAIN_PARTS,
                                     tail: CHAIN_TAIL})
    _check_chain_order(sends, [[head, tail]])


# --- A parked writer whose ring cannot drain --------------------------------

class _Holder(QuicConnectionProtocol):
    """Keeps every chunk it receives, so the sender gets no more credit."""

    made = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.kept = []
        _Holder.made.append(self)

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.kept.append(event.data)


async def _until(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


async def _park(conn, sid, sc_of):
    """Fill sid's ring, then park a drained write of half a ring on it, its
    need armed with the worker."""
    for _ in range(64):
        try:
            conn.send_stream_data(sid, bytes(16 * 1024))
        except StreamRingFull:
            break
    else:
        raise AssertionError("stream ring never filled")
    writer = asyncio.create_task(
        conn.send_stream_data_drained(sid, bytes(RING // 2)))
    t = conn._transport
    await _until(lambda: t.stream_counters(sc_of(sid))[
        "tx_drain_pending_now"] == RING // 2)
    assert not writer.done()
    return writer


@needs_certs
@pytest.mark.parametrize("event", ["reset", "reset_at", "stop_sending",
                                   "close", "peer_close"])
async def test_raw_parked_need_wakes_on_stream_and_connection_end(event):
    """The worker never fires the need (the peer gives no credit); each end
    of the stream or connection still wakes the writer, which raises on a
    stream end and returns on a connection end."""
    _Holder.made.clear()
    port = next_port()
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                            max_stream_data=64 * 1024)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=cfg,
                         create_protocol=_Holder)
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=CA_FILE,
                                 stream_ring_cap=RING, tx_max_queued_bytes=0)
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            q = client._quic
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            writer = await _park(q, sid, lambda s: q._stream_ctxs.get(s, 0))
            await _until(lambda: _Holder.made and _Holder.made[0].kept)
            peer = _Holder.made[0]
            if event == "reset":
                q.reset_stream(sid, 0x10)
            elif event == "reset_at":
                assert q.reset_stream_at_negotiated()
                q.reset_stream(sid, 0x10, reliable_size=RING)
            elif event == "stop_sending":
                peer._quic.stop_stream(sid, 0x20)
            elif event == "close":
                q.close()
            else:
                peer.close()
            if event in ("close", "peer_close"):
                assert await asyncio.wait_for(writer, 5) is None
            else:
                with pytest.raises(ConnectionError):
                    await asyncio.wait_for(writer, 5)
    finally:
        server.close()


@needs_certs
@pytest.mark.parametrize("event", ["reset", "close"])
async def test_wt_parked_need_wakes_on_stream_and_session_end(event):
    """As over raw QUIC, the peer gone silent so the ring cannot drain."""
    port = next_port()

    async def handler(session):
        async for _ in session.events():
            pass

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE)
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE) as wt:
            wt.stream_ring_cap = RING
            sid = await wt.create_stream(bidir=False)
            wt.send_stream_data(sid, b"y" * 1000)
            await _until(lambda: wt.tx_data_ring_used(sid) == 0)
            server.close()
            writer = await _park(wt, sid, lambda s: wt._stream_tx_ctxs.get(s, 0))
            if event == "reset":
                wt.reset_stream(sid, 0x10)
                with pytest.raises(WebTransportError):
                    await asyncio.wait_for(writer, 5)
            else:
                wt.close()
                assert await asyncio.wait_for(writer, 5) is None
    finally:
        server.close()
