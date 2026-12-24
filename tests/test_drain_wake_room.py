"""A writer parked in send_stream_data_drained on a full stream ring is woken
once its write fits, not at every pull from the ring: the worker's rule on
real stream rings, then over raw QUIC and WebTransport connections."""
import asyncio
import gc
import io
import os

import pytest

from aiopquic._binding._transport import (
    DRAIN_FAULT_FULL, DRAIN_FAULT_NEED, DRAIN_FAULT_NEXT, DRAIN_FAULT_OWED,
    TransportContext, _drain_push_faults, _tx_drain_take, stream_buf_free,
    stream_buf_pop_to_bytes,
    stream_buf_set_fin, stream_buf_used, stream_ctx_create, stream_ctx_destroy,
    stream_ctx_ensure_tx, stream_ctx_get_tx, stream_ctx_send_data,
)
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportClient, WebTransportError, WebTransportSession,
    connect_webtransport, serve_webtransport)
from aiopquic.exceptions import StreamRingFull
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.connection import (
    _EVT_ALMOST_READY, _TX_CLOSE, _TX_STOP_SENDING, QuicConnection)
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
    t.set_tx_data_drain_need(sc, NEED, own_full=True)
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


def test_first_park_replaces_only_its_own_full_arm(ring):
    """The need replaces the FULL its own send just armed, and is not a new
    arm; if a pull took that FULL first, nothing is armed."""
    t, sc, tx = ring
    full_send(sc)
    assert pending(t, sc) == FULL
    arms = t.stream_counters(sc)["drain_arms"]
    t.set_tx_data_drain_need(sc, NEED, own_full=True)
    assert pending(t, sc) == NEED
    assert t.stream_counters(sc)["drain_arms"] == arms
    t.clear_tx_data_drain_pending(sc)
    full_send(sc)
    stream_buf_pop_to_bytes(tx, 1)
    assert _tx_drain_take(sc) == FULL
    t.set_tx_data_drain_need(sc, NEED, own_full=True)
    assert pending(t, sc) == 0


def test_rearm_keeps_another_senders_next_pull(ring):
    """A FULL a re-arming writer finds is another send's: it stays a
    next-pull wake."""
    t, sc, tx = ring
    full_send(sc)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEXT


def test_next_pull_arm_is_kept(ring):
    """set_tx_data_drain_pending keeps "next pull" whatever arms follow."""
    t, sc, tx = ring
    t.set_tx_data_drain_pending(sc)
    t.set_tx_data_drain_need(sc, NEED)
    assert pending(t, sc) == NEXT
    full_send(sc)
    t.set_tx_data_drain_need(sc, NEED, own_full=True)
    assert pending(t, sc) == NEXT
    stream_buf_pop_to_bytes(tx, 1)
    assert _tx_drain_take(sc) == NEXT


def test_full_send_over_a_parked_need_is_next_pull(ring):
    """A second writer's full send over a parked need arms NEXT, which its
    own need does not replace: the first writer is not left waiting for
    the second writer's larger need."""
    t, sc, tx = ring
    t.set_tx_data_drain_need(sc, NEED)
    full_send(sc, CAP)
    assert pending(t, sc) == NEXT
    t.set_tx_data_drain_need(sc, CAP, own_full=True)
    assert pending(t, sc) == NEXT
    stream_buf_pop_to_bytes(tx, PULL)
    assert _tx_drain_take(sc) == NEXT


def test_later_next_pull_arm_replaces_a_need(ring):
    t, sc, tx = ring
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


# --- Two writers on one stream, the worker driven by the test --------------

class _SimWorker:
    """Real stream rings behind a QuicConnection or WebTransportSession; the
    test pulls in the worker's place, so the pulls can stop at a chosen
    byte, as when the peer stops granting credit."""

    tx_event_ring_capacity = 0
    tx_event_ring_count = 0

    def __init__(self, kind, monkeypatch, loop):
        self.t = TransportContext()
        self.tx_event_ring_drain_event = asyncio.Event()
        self.sc = stream_ctx_create()
        stream_ctx_ensure_tx(self.sc, CAP)
        self.tx = stream_ctx_get_tx(self.sc)
        if kind == "raw":
            s = QuicConnection(configuration=QuicConfiguration(
                tx_max_queued_bytes=0))
            s._transport = self
            s._stream_ctxs[4] = self.sc
        else:
            monkeypatch.setattr(
                "aiopquic.asyncio.webtransport.stream_ctx_mark_gone",
                lambda sc: None)
            s = WebTransportSession(self, "client", self)
            s._session_ready = loop.create_future()
            s._session_ready.set_result(None)
            s._stream_tx_ctxs[4] = self.sc
        s.tx_event_ring_fill = lambda: 0
        self.s = s

    def tx_send_atomic(self, stream_id, data, end_stream, cnx_ptr, sc, cap,
                       priority=-1, chain=None, order=None):
        return 0 if stream_ctx_send_data(sc, data, CAP, end_stream) == 1 else 2

    def push_stream_data(self, stream_id, sc, data, end_stream,
                         stream_ring_cap=0):
        if stream_ctx_send_data(sc, data, CAP, end_stream) != 1:
            raise StreamRingFull("stream ring full")

    def set_tx_data_drain_need(self, sc, need, own_full=False):
        self.t.set_tx_data_drain_need(sc, need, own_full)

    def set_tx_data_drain_pending(self, sc):
        self.t.set_tx_data_drain_pending(sc)

    def arm_tx_event_ring_drain_pending(self):
        return True

    def pull(self, n):
        """One pull and the worker's drain check, its wake delivered as
        STREAM_TX_DRAINED would be."""
        stream_buf_pop_to_bytes(self.tx, n)
        if _tx_drain_take(self.sc):
            ev = self.s._stream_tx_drain_events.get(4)
            if ev is not None:
                ev.set()

    def close(self):
        stream_buf_pop_to_bytes(self.tx, CAP)
        stream_ctx_destroy(self.sc)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize("kind", ["raw", "wt"])
async def test_small_need_is_not_traded_for_a_larger_one(kind, monkeypatch):
    """W1 parks needing 10 KiB, then W2 needing the whole ring. The pulls
    stop after 50 KiB, as when the peer grants that much more credit and no
    more: W1 must finish, W2 stays parked."""
    sim = _SimWorker(kind, monkeypatch, asyncio.get_running_loop())
    try:
        assert stream_ctx_send_data(sim.sc, bytes(CAP), CAP, False) == 1
        w1 = asyncio.create_task(
            sim.s.send_stream_data_drained(4, bytes(10 * 1024)))
        await _settle()
        w2 = asyncio.create_task(sim.s.send_stream_data_drained(4, bytes(CAP)))
        await _settle()
        assert not w1.done() and not w2.done()
        for _ in range(50 * 1024 // PULL):
            sim.pull(PULL)
            await _settle()
        assert w1.done(), sim.t.stream_counters(sim.sc)
        await w1
        assert not w2.done()
        w2.cancel()
        await asyncio.gather(w2, return_exceptions=True)
    finally:
        sim.close()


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
async def test_refused_wake_is_posted_without_another_pull(kind):
    """A whole-ring write is due only on the pull that empties the ring,
    after which the stream parks. When the RX push refuses that wake, it is
    posted before the worker waits, and the write still goes out."""
    async with STACKS[kind]() as s:
        sid = await s.stream()
        blocks = _blocks(6, 6, RING)
        t = s.conn._transport
        _drain_push_faults(t, len(blocks), DRAIN_FAULT_NEED)
        try:
            for b in blocks:
                await asyncio.wait_for(
                    s.conn.send_stream_data_drained(sid, b), 10)
        finally:
            left = _drain_push_faults(t, 0)
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)
        assert bytes(s.got[sid]) == b"".join(blocks)
        posted = s.conn._transport.counters["drain_owed_posted"]
        assert left < len(blocks) and posted >= len(blocks) - left, (
            left, posted)


@needs_certs
@pytest.mark.parametrize("arm", ["full", "next"])
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_refused_next_pull_wake_is_posted(kind, arm):
    """A refused FULL or NEXT wake is posted the same way: a plain send's
    waiter, or a byte budget's, still wakes."""
    async with STACKS[kind]() as s:
        sid = await s.stream()
        t = s.conn._transport
        ev = s.conn.get_tx_data_drain_event(sid)
        ev.clear()
        _drain_push_faults(
            t, 1, DRAIN_FAULT_FULL if arm == "full" else DRAIN_FAULT_NEXT)
        try:
            s.conn.send_stream_data(sid, bytes(RING))
            if arm == "full":
                for _ in range(64):
                    try:
                        s.conn.send_stream_data(sid, bytes(16 * 1024))
                    except StreamRingFull:
                        break
                else:
                    raise AssertionError("stream ring never filled")
            else:
                s.conn.set_tx_data_drain_pending(sid)
                assert s.conn.tx_data_ring_used(sid) > 0
            await asyncio.wait_for(ev.wait(), 10)
        finally:
            left = _drain_push_faults(t, 0)
        # The post is counted after its push, so the wake can arrive first.
        sc = t.stream_counters(s.sc(sid))
        assert left == 0 and sc["drain_dropped"] == 1, sc
        assert sc["drain_fires"] == 0, sc
        await _until(lambda: t.counters["drain_owed_posted"] >= 1)
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)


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


class _CountedWaits(asyncio.Event):
    """A stream's drain event that counts the waits it ends."""
    waits = 0

    async def wait(self):
        woke = await super().wait()
        self.waits += 1
        return woke


@needs_certs
@pytest.mark.parametrize("kind", sorted(STACKS))
async def test_early_wakes_fall_back_to_a_rearm(kind):
    """Next-pull arms on a parked stream wake its writer short of its write;
    the writer re-arms its need and every write still lands whole."""
    # The receive window keeps each loop turn's drain far below a write.
    server_cfg = QuicConfiguration(
        is_client=False, max_stream_data=16 * 1024,
        **({"alpn_protocols": [ALPN]} if kind == "raw" else {}))
    async with STACKS[kind](server_cfg) as s:
        sid = await s.stream()
        blocks = _blocks(4, 32, RING // 2)
        parks = _count_parks(s.conn)
        wakes = s.conn._stream_tx_drain_events[sid] = _CountedWaits()
        stop = asyncio.Event()

        async def poke():
            while not stop.is_set():
                s.conn.set_tx_data_drain_pending(sid)
                await asyncio.sleep(0)

        poker = asyncio.create_task(poke())
        try:
            for blk in blocks:
                refused = parks.get(sid, 0)
                await asyncio.wait_for(
                    s.conn.send_stream_data_drained(sid, blk), 10)
                # A short wake re-arms; it never retries the send.
                assert parks.get(sid, 0) - refused <= 1, parks
        finally:
            stop.set()
            await poker
        t = s.conn._transport
        fires = t.stream_counters(s.sc(sid))["drain_fires"]
        posted = t.counters["drain_owed_posted"]
        await s.conn.send_stream_data_drained(sid, b"", end_stream=True)
        await s.wait_fins(1)
        assert bytes(s.got[sid]) == b"".join(blocks)
        n = parks.get(sid, 0)
        # Each wait beyond one per refused send followed a short wake.
        assert wakes.waits > n, (wakes.waits, n)
        assert fires + posted >= wakes.waits, (fires, posted, wakes.waits)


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

# A server whose RX ring nobody drains: past its first 64 KiB window it
# grants no more credit. An application that keeps the chunks it reads does
# not stall a sender: reading a chunk releases its credit.
PEER_WINDOW = 64 * 1024


async def _stalled_peer(port):
    """The stalled server and, once the client is connected, its handle for
    the connection: its RX ring is drained only before any stream data."""
    peer = TransportContext()
    peer.start(port=port, cert_file=CERT_FILE, key_file=KEY_FILE,
               is_client=False, rx_data_ring_cap=PEER_WINDOW, alpn=ALPN)

    async def handle():
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while loop.time() < deadline:
            for ev in peer.drain_rx():
                if ev[0] == _EVT_ALMOST_READY and ev[5]:
                    return ev[5]
            await asyncio.sleep(0.005)
        raise AssertionError("stalled peer saw no connection")
    return peer, handle


def _raw_client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             server_name=SNI, cafile=CA_FILE,
                             stream_ring_cap=RING, tx_max_queued_bytes=0)


async def _until(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


async def _park(conn, sid, sc_of):
    """Fill sid's ring, then park a drained write of half a ring on it, its
    need armed with the worker. The ring cannot free that much: the peer's
    credit stops it."""
    for _ in range(64):
        try:
            conn.send_stream_data(sid, bytes(16 * 1024))
        except StreamRingFull:
            break
    else:
        raise AssertionError("stream ring never filled")
    # The refused send's next-pull arm has no waiter here.
    conn.clear_tx_data_drain_pending(sid)
    writer = asyncio.create_task(
        conn.send_stream_data_drained(sid, bytes(RING // 2)))
    t = conn._transport

    def need_armed():
        assert not writer.done(), t.stream_counters(sc_of(sid))
        return t.stream_counters(sc_of(sid))[
            "tx_drain_pending_now"] == RING // 2
    await _until(need_armed)
    return writer


@needs_certs
@pytest.mark.parametrize("event", ["reset", "reset_at", "stop_sending",
                                   "close", "peer_close"])
async def test_raw_parked_need_wakes_on_stream_and_connection_end(event):
    """The worker never fires the need (the peer gives no credit); each end
    of the stream or connection still wakes the writer, which raises on a
    stream end and returns on a connection end."""
    port = next_port()
    peer, peer_handle = await _stalled_peer(port)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_raw_client_cfg()) as client:
            handle = await peer_handle()
            q = client._quic
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            writer = await _park(q, sid, lambda s: q._stream_ctxs.get(s, 0))
            if event == "reset":
                q.reset_stream(sid, 0x10)
            elif event == "reset_at":
                assert q.reset_stream_at_negotiated()
                q.reset_stream(sid, 0x10, reliable_size=RING)
            elif event == "stop_sending":
                peer.push_tx_event(_TX_STOP_SENDING, sid, error_code=0x20,
                                   cnx_ptr=handle)
                peer.wake_up()
            elif event == "close":
                q.close()
            else:
                peer.push_tx_event(_TX_CLOSE, 0, cnx_ptr=handle)
                peer.wake_up()
            if event in ("close", "peer_close"):
                assert await asyncio.wait_for(writer, 5) is None
            else:
                with pytest.raises(ConnectionError):
                    await asyncio.wait_for(writer, 5)
    finally:
        peer.stop()


ALL_DRAIN_FAULTS = (DRAIN_FAULT_NEXT | DRAIN_FAULT_FULL | DRAIN_FAULT_NEED
                    | DRAIN_FAULT_OWED)


async def _hold_owed_wake(conn, sid, sc_of):
    """Arm a next-pull wake on a stream with bytes queued, and refuse every
    push of it, so it stays owed."""
    t = conn._transport
    _drain_push_faults(t, 1 << 30, ALL_DRAIN_FAULTS)
    conn.send_stream_data(sid, bytes(RING))
    conn.set_tx_data_drain_pending(sid)
    sc = sc_of(sid)
    await _until(lambda: t.stream_counters(sc)["drain_dropped"] >= 1)
    assert t.counters["drain_owed_dropped"] == 0


@needs_certs
@pytest.mark.parametrize("end", ["close", "peer_close"])
async def test_raw_owed_wake_is_dropped_with_its_connection(end):
    """An owed wake whose connection closes here, or is closed by the peer
    and deleted, is forgotten with its stream reference; it is never
    posted."""
    port = next_port()
    peer, peer_handle = await _stalled_peer(port)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_raw_client_cfg()) as client:
            handle = await peer_handle()
            q = client._quic
            t = q._transport
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            try:
                await _hold_owed_wake(q, sid, lambda s: q._stream_ctxs.get(s, 0))
                if end == "close":
                    q.close()
                else:
                    peer.push_tx_event(_TX_CLOSE, 0, cnx_ptr=handle)
                    peer.wake_up()
                await _until(lambda: t.counters["drain_owed_dropped"] == 1)
            finally:
                _drain_push_faults(t, 0)
            assert t.counters["drain_owed_posted"] == 0
    finally:
        peer.stop()


@needs_certs
async def test_wt_owed_wake_is_dropped_with_its_session():
    """An owed wake of a WebTransport session is forgotten when the session
    is released, before the session is freed, while its connection lives;
    it is never posted."""
    port = next_port()

    async def handler(session):
        async for _ in session.events():
            pass

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE)
    t = TransportContext()
    t.start(is_client=True, alpn="h3", ca_file=CA_FILE)
    try:
        try:
            wt = WebTransportClient(t, "127.0.0.1", port, "/wt", sni=SNI)
            await wt.open(timeout=5.0)
            wt.stream_ring_cap = RING
            sid = await wt.create_stream(bidir=False)
            await _hold_owed_wake(wt, sid,
                                  lambda s: wt._stream_tx_ctxs.get(s, 0))
            # Freeing the session's state releases it on the worker.
            await wt.detach()
            wt = None
            gc.collect()
            await _until(lambda: t.counters["drain_owed_released"] == 1)
        finally:
            _drain_push_faults(t, 0)
        assert t.counters["drain_owed_dropped"] == 0
        assert t.counters["drain_owed_posted"] == 0
    finally:
        t.stop()
        server.close()


def _dump_line(t, sid, sc):
    out = io.StringIO()
    t.dump_counters(file=out, stream_ctxs={sid: sc})
    return next(ln for ln in out.getvalue().splitlines()
                if ln.strip().startswith(f"sid={sid} "))


@needs_certs
async def test_dump_tells_a_waiting_writer_from_a_stuck_arm():
    """A parked writer's need shows with the ring's free space and is not
    flagged STUCK; a next-pull arm no pull can serve is."""
    port = next_port()
    peer, peer_handle = await _stalled_peer(port)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_raw_client_cfg()) as client:
            await peer_handle()
            q = client._quic
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            writer = await _park(q, sid, lambda s: q._stream_ctxs.get(s, 0))
            sc, t = q._stream_ctxs[sid], q._transport
            line = _dump_line(t, sid, sc)
            free = int(line.split("tx_free=")[1].split()[0])
            assert f"need={RING // 2}" in line and free < RING // 2, line
            assert "waiting for room" in line and "STUCK" not in line, line
            # Once the peer's window is spent no pull can serve this arm.
            await _until(lambda: q.tx_sent_bytes(sid) >= PEER_WINDOW)
            q.set_tx_data_drain_pending(sid)
            line = _dump_line(t, sid, sc)
            assert "pending=next" in line and "STUCK" in line, line
            q.reset_stream(sid, 0x10)
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(writer, 5)
    finally:
        peer.stop()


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
