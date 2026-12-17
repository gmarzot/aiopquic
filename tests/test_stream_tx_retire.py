"""Per-stream TX state goes with the stream's last write: a stream that
never waited on its ring leaves no drain Event behind, and the queued-bytes
sum skips FINed streams once their ring is empty."""
import asyncio
import os

import pytest

from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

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
ALPN = "hq-interop"
N = 200

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.path.exists(CA_FILE),
                       reason="picoquic certs not found"),
]


class _Sink(QuicConnectionProtocol):
    """Reads to FIN and never answers, so bidi streams stay open."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fins = 0

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            self.fins += 1


class _CountingTransport:
    def __init__(self, inner):
        self._inner = inner
        self.used_calls = 0

    def tx_data_ring_used(self, sc):
        self.used_calls += 1
        return self._inner.tx_data_ring_used(sc)

    def __getattr__(self, name):
        return getattr(self._inner, name)


async def _serve(port, sinks):
    def make_sink(*args, **kwargs):
        sinks.append(_Sink(*args, **kwargs))
        return sinks[-1]

    scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return await serve("127.0.0.1", port, configuration=scfg,
                       create_protocol=make_sink)


def _client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             server_name=SNI, cafile=CA_FILE)


async def test_unblocked_streams_leave_no_drain_event():
    port = next_port()
    sinks: list[_Sink] = []
    server = await _serve(port, sinks)
    try:
        async with connect("127.0.0.1", port, configuration=_client_cfg()) as client:
            cq = client._quic
            for _ in range(N):
                sid = cq.get_next_available_stream_id(is_unidirectional=True)
                await cq.send_stream_data_drained(sid, b"x" * 32, end_stream=True)
            assert not cq._stream_tx_drain_events
            async with asyncio.timeout(10):
                while not sinks or sinks[0].fins < N:
                    await asyncio.sleep(0.01)
    finally:
        server.close()


async def test_tx_backlog_skips_drained_fin_streams():
    port = next_port()
    sinks: list[_Sink] = []
    server = await _serve(port, sinks)
    try:
        async with connect("127.0.0.1", port, configuration=_client_cfg()) as client:
            cq = client._quic
            for _ in range(N):
                sid = cq.get_next_available_stream_id()
                cq.send_stream_data(sid, b"x" * 32, end_stream=True)
            # The peer has every FIN, so every ring is empty; it never
            # answers, so the streams stay open.
            async with asyncio.timeout(10):
                while not sinks or sinks[0].fins < N:
                    await asyncio.sleep(0.01)
            assert len(cq._stream_ctxs) >= N
            inner = cq._transport
            counting = _CountingTransport(inner)
            cq._transport = counting
            try:
                assert cq._tx_backlog() == 0
                counting.used_calls = 0
                assert cq._tx_backlog() == 0
            finally:
                cq._transport = inner
            assert counting.used_calls == 0
    finally:
        server.close()
