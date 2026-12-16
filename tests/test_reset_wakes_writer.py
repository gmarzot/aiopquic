"""reset_stream() wakes a writer parked on the stream, drops the stream
from the TX backlog at once, and later writes raise: raw QUIC and
WebTransport."""
import asyncio
import os

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.webtransport import (
    WebTransportError, connect_webtransport, serve_webtransport)
from aiopquic.quic.configuration import QuicConfiguration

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

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.path.exists(CA_FILE),
                       reason="picoquic certs not found"),
]

CHUNK = b"x" * (1 << 20)


def _client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=["hq-interop"],
                             server_name=SNI, cafile=CA_FILE,
                             tx_max_queued_bytes=0)


async def _stalled_peer(port):
    """A server that never reads: its stream credit runs out."""
    t = TransportContext()
    t.start(port=port, cert_file=CERT_FILE, key_file=KEY_FILE,
            is_client=False, rx_data_ring_cap=65536, alpn="hq-interop")
    return t


async def _fill(quic, sid):
    """Write until the stream ring is full."""
    for _ in range(64):
        try:
            quic.send_stream_data(sid, CHUNK)
        except BufferError:
            return
    raise AssertionError("stream ring never filled")


async def _park_on_gate(conn, sid):
    """Arm the stream's drain event until a waiter stays parked."""
    for _ in range(20):
        ev = conn.get_tx_data_drain_event(sid)
        ev.clear()
        conn.set_tx_data_drain_pending(sid)
        waiter = asyncio.create_task(ev.wait())
        await asyncio.sleep(0.1)
        if not waiter.done():
            return waiter
    raise AssertionError("drain event kept firing")


async def test_raw_reset_wakes_drained_writer():
    port = next_port()
    peer = await _stalled_peer(port)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_client_cfg()) as client:
            q = client._quic
            parked = q.get_next_available_stream_id(is_unidirectional=True)
            other = q.get_next_available_stream_id(is_unidirectional=True)
            await _fill(q, parked)
            q.send_stream_data(other, b"y" * 1000)
            writer = asyncio.create_task(
                q.send_stream_data_drained(parked, CHUNK))
            await asyncio.sleep(0.1)
            assert not writer.done(), "writer did not park on the full ring"
            owned = len(q._sc_owned)

            q.reset_stream(parked, 0x10)

            # Synchronous: no worker round trip.
            assert parked not in q._tx_open
            assert parked not in q._stream_tx_drain_events
            assert q.tx_data_ring_used(parked) == 0
            assert not q.stream_released(parked)  # until the reset is acked
            assert other in q._tx_open
            with pytest.raises(ConnectionError):
                q.send_stream_data(parked, b"w")
            with pytest.raises(ConnectionError):
                await q.send_stream_data_drained(parked, b"w")
            assert len(q._sc_owned) == owned
            # The first real suspension: the stream may be retired after it.
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(writer, 0.05)
            q.send_stream_data(other, b"y")
    finally:
        peer.stop()


async def test_raw_reset_sets_byte_gate_event():
    """A writer on the clear-arm-recheck-wait byte gate wakes on reset."""
    port = next_port()
    peer = await _stalled_peer(port)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_client_cfg()) as client:
            q = client._quic
            sid = q.get_next_available_stream_id(is_unidirectional=True)
            await _fill(q, sid)
            waiter = await _park_on_gate(q, sid)

            q.reset_stream(sid, 0x10)
            assert q._tx_backlog() == 0
            await asyncio.wait_for(waiter, 0.05)
    finally:
        peer.stop()


async def test_wt_reset_sets_byte_gate_event():
    port = next_port()

    async def handler(session):
        async for _ in session.events():
            pass

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt",
        handler=handler, cert_file=CERT_FILE, key_file=KEY_FILE)
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE) as wt:
            sid = await wt.create_stream(bidir=False)
            wt.send_stream_data(sid, b"y" * 1000)
            await asyncio.sleep(0.2)
            server.close()
            for _ in range(64):
                try:
                    wt.send_stream_data(sid, CHUNK)
                except BufferError:
                    break
            waiter = await _park_on_gate(wt, sid)

            wt.reset_stream(sid, 0x10)
            assert wt._tx_backlog() == 0
            await asyncio.wait_for(waiter, 0.05)
            with pytest.raises(WebTransportError):
                wt.send_stream_data(sid, b"w")
    finally:
        server.close()
