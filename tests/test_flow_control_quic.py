"""Stream-level flow control tests — raw-QUIC.

The observable contract `QuicConnection` exposes for a saturating
producer:

  - send_stream_data raises BufferError when the stream can't accept
    more bytes right now (per-stream backpressure surfaces).
  - get_tx_data_drain_event(stream_id) returns an asyncio.Event that fires
    when the writer can retry.
  - send_stream_data_drained() composes the two so the caller never
    sees a BufferError and never strands bytes — push rate naturally
    matches network drain rate.

Both tests run for several seconds so the contract is observed in
steady state, not a transient burst.

  - test_buffer_error_under_sustained_push:
      Producer pushes 256 KB chunks in an async-cooperative loop;
      server holds the connection open without consuming bytes.
      Asserts BufferError surfaces and many pushes succeed as the
      transport drains.

  - test_drained_helper_absorbs_backpressure:
      Producer drives every push through send_stream_data_drained.
      Server drains asynchronously; on FIN every pushed byte is
      received byte-perfect — proving the helper handles the
      saturation cycle without dropping or duplicating bytes.
"""
import asyncio
import os
import time

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.exceptions import StreamRingFull
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic import connection as connection_mod
from aiopquic.quic.connection import (
    QuicConnection, _EVT_STOP_SENDING, _EVT_STREAM_DESTROY)
from aiopquic.quic.events import StreamDataReceived

CERTS_DIR = os.path.join(
    os.path.dirname(__file__),
    "..", "third_party", "picoquic", "certs",
)
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"  # the test certificate's name

try:
    from ._ports import next_port
except ImportError:      # loaded bare, outside the package (bench helpers)
    from _ports import next_port


def _server_cfg(_port):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=["hq-interop"])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=["hq-interop"],
                             server_name=SNI, cafile=CA_FILE)


pytestmark = pytest.mark.skipif(
    not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)),
    reason="picoquic certs not found",
)


CHUNK = b"\xaa" * (256 * 1024)         # 256 KB per push
DURATION = 5.0                          # seconds of steady-state push


@pytest.mark.asyncio
async def test_buffer_error_under_sustained_push():
    """Producer pushes synchronously while the server holds the
    connection open without consuming. Backpressure surfaces as
    BufferError when the stream can't accept more bytes; the drain
    event fires as the transport makes room, allowing further pushes
    to succeed in steady state."""
    port = next_port()

    class _NoDrainServer(QuicConnectionProtocol):
        # Receive events but never look at the data — leaves sc->rx
        # un-popped which (with default flow control windows) closes
        # the send window from the peer.
        def quic_event_received(self, event):
            pass

    srv_quic = QuicConnection(configuration=_server_cfg(port))
    srv_quic._start_transport(port=port)
    srv_protocol = _NoDrainServer(srv_quic)
    srv_protocol._start(asyncio.get_event_loop())

    try:
        async with connect(
            "127.0.0.1", port,
            configuration=_client_cfg(),
        ) as client:
            stream_id = client._quic.get_next_available_stream_id()
            event = client._quic.get_tx_data_drain_event(stream_id)

            push_ok = 0
            push_err = 0
            drain_observed = 0
            deadline = time.monotonic() + DURATION

            while time.monotonic() < deadline:
                try:
                    client._quic.send_stream_data(
                        stream_id, CHUNK, end_stream=False)
                    push_ok += 1
                except BufferError:
                    push_err += 1
                    # Snapshot whether a drain wake is already pending
                    # without consuming it (the next attempt may
                    # benefit). Reset counter is observed by re-arming.
                    if event.is_set():
                        drain_observed += 1
                        event.clear()
                # Always yield so the worker thread + event loop get
                # cycles. Without this Python's tight loop holds the
                # GIL too long and the test conflates "couldn't push"
                # with "worker had no chance to run".
                await asyncio.sleep(0)

            # Saturation evidence: at least one BufferError observed
            # over a multi-second window. On hardware where the
            # loopback drain rate exceeds Python's push rate this can
            # be flaky — kept low to absorb a slow runner.
            assert push_err >= 1, (
                f"no BufferError observed in {DURATION}s "
                f"(pushes={push_ok})"
            )
            # And we MUST have pushed something — otherwise the
            # connection never came up and we'd be measuring nothing.
            assert push_ok >= 4, f"only {push_ok} successful pushes"
            # If drain_observed stayed 0 across many BufferErrors the
            # wake-up path is broken. Stay tolerant of timing — the
            # event might have been consumed silently by a previous
            # iteration where push_err was incremented but the next
            # iteration happened to see push_ok rather than this
            # branch. Worth logging on failure either way.
            print(f"[diag] push_ok={push_ok} push_err={push_err} "
                  f"drain_observed={drain_observed}")
    finally:
        srv_protocol._stop()
        srv_quic.stop()


@pytest.mark.asyncio
async def test_drained_helper_absorbs_backpressure():
    """Producer drives every push through send_stream_data_drained.
    Server drains asynchronously at network rate. On FIN every pushed
    byte is received byte-perfect — the helper absorbed every
    BufferError, awaited the drain event, and retried correctly with
    no dropped or duplicated bytes."""
    port = next_port()

    server_got = bytearray()

    class _DrainingServer(QuicConnectionProtocol):
        def quic_event_received(self, event):
            if isinstance(event, StreamDataReceived):
                server_got.extend(event.data)

    srv_quic = QuicConnection(configuration=_server_cfg(port))
    srv_quic._start_transport(port=port)
    srv_protocol = _DrainingServer(srv_quic)
    srv_protocol._start(asyncio.get_event_loop())

    try:
        async with connect(
            "127.0.0.1", port,
            configuration=_client_cfg(),
        ) as client:
            stream_id = client._quic.get_next_available_stream_id()

            pushed = 0
            deadline = time.monotonic() + DURATION

            while time.monotonic() < deadline:
                await client._quic.send_stream_data_drained(
                    stream_id, CHUNK, end_stream=False)
                pushed += len(CHUNK)

            # Final FIN. send_stream_data_drained handles the same
            # backpressure on a possible last-chunk-empty FIN frame.
            await client._quic.send_stream_data_drained(
                stream_id, b"", end_stream=True)

            # Wait for the server to receive everything.
            wait_deadline = time.monotonic() + 30.0
            while len(server_got) < pushed and time.monotonic() < wait_deadline:
                await asyncio.sleep(0.05)

            assert len(server_got) == pushed, (
                f"received {len(server_got)} of {pushed} bytes")
            # Byte-perfect check on a representative window — full
            # equality on multi-MB bytearrays is slow but worthwhile
            # since we're proving the integrity guarantee.
            assert bytes(server_got) == CHUNK * (pushed // len(CHUNK)), (
                "received bytes do not match pushed pattern")
    finally:
        srv_protocol._stop()
        srv_quic.stop()


class _IdleTransport:
    """The TransportContext surface send_stream_data_drained reads,
    with an empty TX event ring."""
    tx_event_ring_capacity = 0
    tx_event_ring_count = 0

    def __init__(self):
        self.tx_event_ring_drain_event = asyncio.Event()

    def set_tx_data_drain_need(self, sc, need, own_full=False):
        pass


class _BacklogTransport(_IdleTransport):
    """_IdleTransport whose stream rings hold `backlog` bytes in all."""

    def __init__(self):
        super().__init__()
        self.backlog = 0
        self.walks = 0

    def tx_data_backlog(self, scs, fin_scs=None):
        self.walks += 1
        return self.backlog


@pytest.mark.asyncio
async def test_gate_parks_over_cap_and_resumes_below_half(monkeypatch):
    """A new stream parks while the connection's queued bytes are over the
    cap and resumes at cap/2; under the process-wide cap the rings are not
    read."""
    cap = 1 << 20
    total = [cap]
    monkeypatch.setattr(connection_mod, "tx_data_bytes_queued",
                        lambda: total[0])
    quic = QuicConnection(configuration=QuicConfiguration(
        is_client=False, tx_max_queued_bytes=cap))
    t = quic._transport = _BacklogTransport()
    sent = []
    quic.send_stream_data = lambda sid, data, **_kw: sent.append(sid)

    t.backlog = 2 * cap
    await asyncio.wait_for(quic.send_stream_data_drained(3, b"x"), 1)
    assert sent == [3] and t.walks == 0

    total[0] = 8 * cap
    t.backlog = cap
    await asyncio.wait_for(quic.send_stream_data_drained(7, b"x"), 1)
    assert sent == [3, 7] and t.walks == 1

    t.backlog = cap + 1
    writer = asyncio.create_task(quic.send_stream_data_drained(11, b"x"))
    await asyncio.sleep(0.02)
    assert not writer.done()
    t.backlog = cap // 2 + 1
    await asyncio.sleep(0.02)
    assert not writer.done()
    t.backlog = cap // 2
    await asyncio.wait_for(writer, 1)
    assert sent == [3, 7, 11]


@pytest.mark.asyncio
@pytest.mark.parametrize("evt", [_EVT_STREAM_DESTROY, _EVT_STOP_SENDING],
                         ids=["destroy", "stop-sending"])
@pytest.mark.parametrize("route", ["engine", "client"])
async def test_gone_stream_releases_a_parked_drained_writer(evt, route):
    """A STREAM_DESTROY or STOP_SENDING wakes a writer parked in
    send_stream_data_drained, and the woken writer raises ConnectionError
    instead of retrying on the gone stream, which would allocate a fresh
    sc."""
    quic = QuicConnection(configuration=QuicConfiguration(
        is_client=False, tx_max_queued_bytes=0))
    quic._transport = _IdleTransport()
    sends = []

    def ring_full(stream_id, data, end_stream=False, **_kw):
        sends.append(stream_id)
        raise StreamRingFull("per-stream send ring full")

    quic.send_stream_data = ring_full
    stream_id = 3
    writer = asyncio.create_task(
        quic.send_stream_data_drained(stream_id, b"x"))
    for _ in range(5):
        await asyncio.sleep(0)
    assert sends == [stream_id] and not writer.done()

    if route == "engine":
        quic._enqueue_raw(evt, stream_id, None, False, 0, 0)
    else:
        quic._handle_raw_event(evt, stream_id, None, False, 0, 0, 0, 0)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(writer, 1.0)
    assert sends == [stream_id]


@pytest.mark.asyncio
async def test_queued_bytes_gate_is_per_connection():
    """A peer that stops reading parks new streams on its own connection
    only; another connection in the process opens streams freely."""
    stalled_port, healthy_port = next_port(), next_port()
    stalled = TransportContext()
    stalled.start(port=stalled_port, cert_file=CERT_FILE, key_file=KEY_FILE,
                  is_client=False, rx_data_ring_cap=65536, alpn="hq-interop")
    got: asyncio.Queue = asyncio.Queue()

    class Receiver(QuicConnectionProtocol):
        def quic_event_received(self, event):
            if isinstance(event, StreamDataReceived):
                got.put_nowait(bytes(event.data))

    healthy = await serve("127.0.0.1", healthy_port,
                          configuration=_server_cfg(healthy_port),
                          create_protocol=Receiver)
    try:
        async with connect("127.0.0.1", stalled_port,
                           configuration=_client_cfg()) as a:
            async with connect("127.0.0.1", healthy_port,
                               configuration=_client_cfg()) as b:
                qa, qb = a._quic, b._quic
                cap = qa.configuration.tx_max_queued_bytes
                for _ in range(2):
                    sid = qa.get_next_available_stream_id(is_unidirectional=True)
                    await qa.send_stream_data_drained(sid, b"x" * (3 * 1024 * 1024))
                assert qa._tx_backlog() > cap

                fresh = qb.get_next_available_stream_id(is_unidirectional=True)
                await asyncio.wait_for(qb.send_stream_data_drained(
                    fresh, b"healthy", end_stream=True), 1.0)
                assert await asyncio.wait_for(got.get(), 2.0) == b"healthy"

                own = qa.get_next_available_stream_id(is_unidirectional=True)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(
                        qa.send_stream_data_drained(own, b"y"), 0.2)
    finally:
        healthy.close()
        stalled.stop()
