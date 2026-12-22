"""send_stream_data_drained waits on the one drain Event the failed send
armed, with no task per wait, and re-arms a stream wake that freed less
than the write needs instead of retrying the send: raw QUIC and
WebTransport."""
import asyncio
import os

import pytest

from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportError, WebTransportSession, connect_webtransport,
    serve_webtransport)
from aiopquic.exceptions import StreamRingFull
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.connection import QuicConnection
from aiopquic.quic.events import (
    StreamDataReceived, WebTransportNewStream, WebTransportStreamDataReceived)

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

DATA = b"d" * 1000
NEED = len(DATA)


class FakeRings:
    """Per-sc free bytes and an event-ring-full switch behind the send
    primitives of both stacks."""

    def __init__(self):
        self.tx_event_ring_drain_event = asyncio.Event()
        self.tx_event_ring_capacity = 0
        self.tx_event_ring_count = 0
        self.event_ring_full = False
        self.free = {}
        self.attempts = []
        self.arms = []
        self.needs = []
        self.on_arm = None

    def push(self, stream_id, sc, data):
        self.attempts.append(stream_id)
        if self.event_ring_full:
            return 1
        if self.free[sc] < len(data):
            return 2
        self.free[sc] -= len(data)
        return 0

    def tx_send_atomic(self, stream_id, data, end_stream, cnx_ptr, sc,
                       cap, priority=-1, chain=None, order=None):
        return self.push(stream_id, sc, data)

    def push_stream_data(self, stream_id, sc, data, end_stream,
                         stream_ring_cap=0):
        rc = self.push(stream_id, sc, data)
        if rc == 1:
            raise BufferError("TX event ring full")
        if rc == 2:
            raise StreamRingFull("WT TX ring full")

    def set_tx_data_drain_pending(self, sc):
        self.arms.append(sc)
        if self.on_arm is not None:
            self.on_arm(sc)

    def set_tx_data_drain_need(self, sc, need, own_full=False):
        self.needs.append((sc, need))
        if self.on_arm is not None:
            self.on_arm(sc)

    def arm_tx_event_ring_drain_pending(self):
        return True


class Stack:
    """One raw QUIC connection or WT session on FakeRings, its streams
    already open with full rings."""

    def __init__(self, kind, monkeypatch):
        self.kind = kind
        self.rings = rings = FakeRings()
        mod = ("aiopquic.quic.connection" if kind == "raw"
               else "aiopquic.asyncio.webtransport")
        monkeypatch.setattr(f"{mod}.stream_ctx_get_tx", lambda sc: sc)
        monkeypatch.setattr(f"{mod}.stream_buf_free", lambda tx: rings.free[tx])
        if kind == "raw":
            s = QuicConnection(configuration=QuicConfiguration(
                tx_max_queued_bytes=0))
            s._transport = rings
            self.ctxs = s._stream_ctxs
            self.gone_error = ConnectionError
        else:
            monkeypatch.setattr(
                "aiopquic.asyncio.webtransport.stream_ctx_mark_gone",
                lambda sc: None)
            s = WebTransportSession(rings, "client", rings)
            s._session_ready = asyncio.get_running_loop().create_future()
            s._session_ready.set_result(None)
            self.ctxs = s._stream_tx_ctxs
            self.gone_error = WebTransportError
        s.tx_event_ring_fill = lambda: 0
        self.s = s

    def open(self, sid, free=0):
        sc = 0x1000 + sid
        self.ctxs[sid] = sc
        self.rings.free[sc] = free
        return sc

    def write(self, sid, data=DATA):
        return asyncio.create_task(self.s.send_stream_data_drained(sid, data))

    def stream_event(self, sid):
        return self.s._stream_tx_drain_events[sid]

    def close(self):
        if self.kind == "raw":
            self.s._closed = True
        else:
            self.s._session_closed.set()
        for ev in self.s._stream_tx_drain_events.values():
            ev.set()
        self.rings.tx_event_ring_drain_event.set()


@pytest.fixture(params=["raw", "wt"])
async def stack(request, monkeypatch):
    return Stack(request.param, monkeypatch)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_resumes_on_stream_drain_only(stack):
    sc = stack.open(4)
    w = stack.write(4)
    await settle()
    assert stack.rings.attempts == [4] and not w.done()

    stack.rings.free[sc] = NEED
    stack.rings.tx_event_ring_drain_event.set()
    await settle()
    assert stack.rings.attempts == [4] and not w.done()

    stack.stream_event(4).set()
    await asyncio.wait_for(w, 1)
    assert stack.rings.attempts == [4, 4]


async def test_resumes_on_event_ring_drain_only(stack):
    stack.open(4, free=NEED)
    stack.rings.event_ring_full = True
    w = stack.write(4)
    await settle()
    assert stack.rings.attempts == [4] and not w.done()

    stack.rings.event_ring_full = False
    stack.s.get_tx_data_drain_event(4).set()
    await settle()
    assert stack.rings.attempts == [4] and not w.done()

    stack.rings.tx_event_ring_drain_event.set()
    await asyncio.wait_for(w, 1)
    assert stack.rings.attempts == [4, 4]


async def test_full_stream_ring_arms_the_write_need(stack):
    """The worker is asked to wake the stream once the write fits; a full
    TX event ring arms no stream need."""
    sc = stack.open(4)
    stack.open(8, free=NEED)
    w4 = stack.write(4)
    await settle()
    assert stack.rings.needs == [(sc, NEED)]
    stack.rings.event_ring_full = True
    w8 = stack.write(8)
    await settle()
    assert stack.rings.needs == [(sc, NEED)]
    assert stack.rings.arms == []
    stack.close()
    await asyncio.wait_for(asyncio.gather(w4, w8), 1)


async def test_futile_wake_rearms_without_send(stack):
    sc = stack.open(4)
    w = stack.write(4)
    await settle()
    ev = stack.stream_event(4)
    for freed in (1, NEED // 2, NEED - 1):
        stack.rings.free[sc] = freed
        ev.set()
        await settle()
        assert not w.done()
        assert not ev.is_set(), "the re-arm clears the Event before waiting"
    assert stack.rings.attempts == [4]
    assert stack.rings.needs == [(sc, NEED)] * 4

    stack.rings.free[sc] = NEED
    ev.set()
    await asyncio.wait_for(w, 1)
    assert stack.rings.attempts == [4, 4]
    assert stack.rings.needs == [(sc, NEED)] * 4
    assert stack.rings.arms == []


async def test_drain_between_check_and_arm_is_not_lost(stack):
    """A drain that lands before the re-arm fires nothing: the recheck
    after the arm sees its room."""
    sc = stack.open(4)
    w = stack.write(4)
    await settle()
    stack.rings.free[sc] = NEED - 1

    def drained(armed):
        stack.rings.free[armed] = NEED
    stack.rings.on_arm = drained
    stack.stream_event(4).set()
    await asyncio.wait_for(w, 1)
    assert stack.rings.attempts == [4, 4]


async def test_no_task_per_wait(stack, monkeypatch):
    created = []
    real = asyncio.get_running_loop().create_task

    def counting(*args, **kwargs):
        created.append(args)
        return real(*args, **kwargs)
    sc = stack.open(4)
    w = stack.write(4)
    monkeypatch.setattr(asyncio.get_running_loop(), "create_task", counting)
    monkeypatch.setattr(asyncio, "create_task", counting)
    monkeypatch.setattr(asyncio, "ensure_future", counting)
    mine = {asyncio.current_task(), w}
    await settle()
    assert asyncio.all_tasks() == mine
    stack.rings.free[sc] = 1
    stack.stream_event(4).set()
    await settle()
    assert asyncio.all_tasks() == mine
    stack.rings.free[sc] = NEED
    stack.rings.event_ring_full = True
    stack.stream_event(4).set()
    await settle()
    assert asyncio.all_tasks() == mine and not w.done()
    stack.rings.event_ring_full = False
    stack.rings.tx_event_ring_drain_event.set()
    await asyncio.wait_for(w, 1)
    assert created == []


@pytest.mark.parametrize("parked", ["stream", "ring", "refill"])
async def test_close_while_parked_returns(stack, parked):
    sc = stack.open(4, free=NEED if parked == "ring" else 0)
    stack.rings.event_ring_full = parked == "ring"
    w = stack.write(4)
    await settle()
    if parked == "refill":
        stack.rings.free[sc] = 1
        stack.stream_event(4).set()
        await settle()
    assert not w.done()
    stack.close()
    assert await asyncio.wait_for(w, 1) is None
    assert stack.rings.attempts == [4]


@pytest.mark.parametrize("parked", ["stream", "ring", "refill"])
async def test_reset_while_parked_raises(stack, parked):
    sc = stack.open(4, free=NEED if parked == "ring" else 0)
    stack.rings.event_ring_full = parked == "ring"
    w = stack.write(4)
    await settle()
    if parked == "refill":
        stack.rings.free[sc] = 1
        stack.stream_event(4).set()
        await settle()
    assert not w.done()
    stack.s._drop_stream_tx(4)
    if parked == "ring":
        stack.rings.event_ring_full = False
        stack.rings.tx_event_ring_drain_event.set()
    with pytest.raises(stack.gone_error):
        await asyncio.wait_for(w, 1)


async def test_writers_parked_on_one_stream_all_resume(stack):
    sc = stack.open(4)
    writers = [stack.write(4) for _ in range(3)]
    await settle()
    assert stack.rings.attempts == [4, 4, 4]
    ev = stack.stream_event(4)

    stack.rings.free[sc] = NEED
    ev.set()
    await settle()
    assert sum(w.done() for w in writers) == 1
    assert stack.rings.attempts == [4] * 4, "the others re-armed without a send"

    stack.rings.free[sc] = 2 * NEED
    ev.set()
    await asyncio.wait_for(asyncio.gather(*writers), 1)
    assert stack.rings.attempts == [4] * 6
    assert stack.rings.free[sc] == 0


async def test_streams_do_not_wake_each_other(stack):
    a, b = stack.open(4), stack.open(8)
    wa, wb = stack.write(4), stack.write(8)
    await settle()

    stack.rings.free[a] = NEED
    stack.stream_event(4).set()
    await asyncio.wait_for(wa, 1)
    await settle()
    assert not wb.done()
    assert stack.rings.attempts == [4, 8, 4]

    stack.rings.free[b] = 1
    stack.stream_event(8).set()
    await settle()
    assert stack.rings.needs == [(a, NEED), (b, NEED), (b, NEED)]
    assert not wb.done()

    stack.rings.free[b] = NEED
    stack.stream_event(8).set()
    await asyncio.wait_for(wb, 1)
    assert stack.rings.attempts == [4, 8, 4, 8]


# Over real connections: a ring smaller than three writes keeps the
# writers parked on stream wakes, most of which free too little.

RING = 256 * 1024
CHUNKS = 48
needs_certs = pytest.mark.skipif(not os.path.exists(CA_FILE),
                                 reason="picoquic certs not found")


def _chunk(writer, i):
    return bytes([(writer * 64 + i) % 251 + 1]) * (RING // 2 + 4096)


def _count_ring_full(conn):
    counts = {"sends": 0, "ring_full": 0}
    send = conn.send_stream_data

    def counted(*args, **kwargs):
        counts["sends"] += 1
        try:
            return send(*args, **kwargs)
        except StreamRingFull:
            counts["ring_full"] += 1
            raise
    conn.send_stream_data = counted
    return counts


async def _write_all(conn, a, b):
    """Three writers on stream a, one on stream b, then FIN on both."""
    async def writer(sid, n):
        for i in range(CHUNKS):
            await conn.send_stream_data_drained(sid, _chunk(n, i))
    await asyncio.wait_for(asyncio.gather(
        writer(a, 0), writer(a, 1), writer(a, 2), writer(b, 3)), 60)
    await conn.send_stream_data_drained(a, b"", end_stream=True)
    await conn.send_stream_data_drained(b, b"", end_stream=True)


def _check(got, a, b):
    size = RING // 2 + 4096
    for sid, writers in ((a, (0, 1, 2)), (b, (3,))):
        data = bytes(got[sid])
        assert len(data) == size * CHUNKS * len(writers)
        blocks = sorted(data[i:i + size] for i in range(0, len(data), size))
        assert blocks == sorted(_chunk(n, i) for n in writers
                                for i in range(CHUNKS))


@needs_certs
async def test_raw_writers_over_a_small_ring():
    port = next_port()
    got = {}
    fins = set()
    done = asyncio.Event()

    class Sink(QuicConnectionProtocol):
        def quic_event_received(self, event):
            if isinstance(event, StreamDataReceived):
                got.setdefault(event.stream_id, bytearray()).extend(event.data)
                if event.end_stream:
                    fins.add(event.stream_id)
                    if len(fins) == 2:
                        done.set()

    cfg = QuicConfiguration(is_client=False, alpn_protocols=["hq-interop"])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=cfg,
                         create_protocol=Sink)
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=["hq-interop"],
                                 server_name=SNI, cafile=CA_FILE,
                                 stream_ring_cap=RING)
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            q = client._quic
            a = q.get_next_available_stream_id(is_unidirectional=True)
            b = q.get_next_available_stream_id(is_unidirectional=True)
            counts = _count_ring_full(q)
            await _write_all(q, a, b)
            await asyncio.wait_for(done.wait(), 30)
            _check(got, a, b)
            assert counts["ring_full"] > 0, counts
    finally:
        server.close()


@needs_certs
async def test_wt_writers_over_a_small_ring():
    port = next_port()
    got = {}
    fins = asyncio.Queue()

    async def handler(session):
        async def read(sid):
            async for ev in session.receive_stream_data(sid):
                if isinstance(ev, WebTransportStreamDataReceived):
                    got.setdefault(sid, bytearray()).extend(ev.data)
                    if ev.end_stream:
                        fins.put_nowait(sid)
                        return

        async for ev in session.events():
            if isinstance(ev, WebTransportNewStream):
                asyncio.create_task(read(ev.stream_id))

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler,
        cert_file=CERT_FILE, key_file=KEY_FILE)
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE) as wt:
            wt.stream_ring_cap = RING
            a = await wt.create_stream(bidir=False)
            b = await wt.create_stream(bidir=False)
            counts = _count_ring_full(wt)
            await _write_all(wt, a, b)
            ends = {await asyncio.wait_for(fins.get(), 30) for _ in range(2)}
            assert len(ends) == 2
            # Server-side stream ids equal the client's.
            _check(got, a, b)
            assert counts["ring_full"] > 0, counts
    finally:
        server.close()


def test_stream_ring_full_is_a_buffer_error():
    assert issubclass(StreamRingFull, BufferError)
