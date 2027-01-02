"""One RX wake routes at most 256 events that carry work; teardown entries
ride along uncounted. Stream release keeps pace with a busy loop, and a
burst of real work is still spread over wakes."""
import asyncio
import collections
import os
import threading
import time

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
WORK = 256

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.path.exists(CA_FILE),
                       reason="picoquic certs not found"),
]


class _Sink(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fins = 0
        self.fins_per_drain = collections.Counter()

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            self.fins += 1
            # rx_clears advances once per drain: one key per drain.
            self.fins_per_drain[self._quic._transport.rx_clears] += 1


def _backlog(transport) -> int:
    c = transport.counters
    return c["rx_event_ring_count_now"] + c["rx_overflow_depth_now"]


def _block_until(cond, limit=10.0) -> None:
    """Hold the loop, as a busy one does, until cond() holds."""
    deadline = time.monotonic() + limit
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.001)


async def _one_reader_turn() -> None:
    # The next turn's poll sees the wake; its reader runs once, after
    # this task's step.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def _pair(port, sinks):
    def make_sink(*args, **kwargs):
        sinks.append(_Sink(*args, **kwargs))
        return sinks[-1]

    scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=scfg,
                         create_protocol=make_sink)
    ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             server_name=SNI, cafile=CA_FILE)
    return server, ccfg


def _peer_thread(port, role, ready, stop):
    """The peer on its own loop and transport, so the sender's transport
    carries only its own streams' teardown."""
    async def main():
        if role == "server":
            scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
            scfg.load_cert_chain(CERT_FILE, KEY_FILE)
            server = await serve("127.0.0.1", port, configuration=scfg,
                                 create_protocol=_Sink)
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.05)
            server.close()
            return
        ready.wait(5)
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=CA_FILE)
        async with connect("127.0.0.1", port, configuration=ccfg,
                           create_protocol=_Sink):
            while not stop.is_set():
                await asyncio.sleep(0.05)

    asyncio.run(main())


async def _flood_teardown(quic) -> None:
    burst, rounds = 400, 8
    t = quic._transport
    worst = 0
    for _ in range(rounds):
        before = _backlog(t)
        for _ in range(burst):
            sid = quic.get_next_available_stream_id(is_unidirectional=True)
            quic.send_stream_data(sid, b"x" * 32, end_stream=True)
        _block_until(lambda: _backlog(t) >= before + burst)
        await _one_reader_turn()
        worst = max(worst, len(quic._stream_ctxs))
    # Retired streams are released in the turn their teardown lands.
    assert worst <= burst // 4, (worst, _backlog(t))
    async with asyncio.timeout(10):
        while quic._stream_ctxs or _backlog(t):
            await asyncio.sleep(0.01)
    assert not quic._sc_owned


@pytest.mark.parametrize("sender", ["server", "client"])
async def test_teardown_keeps_pace_with_busy_loop(sender):
    """The sender's only RX events are its streams' STREAM_DESTROYs: the
    server through its engine, the client through its own connection."""
    port = next_port()
    ready, stop = threading.Event(), threading.Event()
    peer = "client" if sender == "server" else "server"
    thread = threading.Thread(target=_peer_thread,
                              args=(port, peer, ready, stop), daemon=True)
    thread.start()
    try:
        if sender == "client":
            assert ready.wait(5), "server thread did not start"
            ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                     server_name=SNI, cafile=CA_FILE)
            async with connect("127.0.0.1", port, configuration=ccfg) as client:
                await _flood_teardown(client._quic)
            return
        conns: list[QuicConnectionProtocol] = []

        def make(*args, **kwargs):
            conns.append(QuicConnectionProtocol(*args, **kwargs))
            return conns[-1]

        scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
        scfg.load_cert_chain(CERT_FILE, KEY_FILE)
        server = await serve("127.0.0.1", port, configuration=scfg,
                             create_protocol=make)
        try:
            ready.set()
            async with asyncio.timeout(10):
                while not conns or not conns[0]._quic._connected:
                    await asyncio.sleep(0.01)
            await _flood_teardown(conns[0]._quic)
        finally:
            server.close()
    finally:
        stop.set()
        thread.join(5)


async def test_burst_of_work_spreads_over_wakes():
    """FINs carry work: one wake routes at most WORK of them."""
    burst = 600
    port = next_port()
    sinks: list[_Sink] = []
    server, ccfg = await _pair(port, sinks)
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            async with asyncio.timeout(10):
                while not sinks:
                    await asyncio.sleep(0.01)
            sink = sinks[0]
            st = sink._quic._transport
            cq = client._quic
            for _ in range(burst):
                sid = cq.get_next_available_stream_id(is_unidirectional=True)
                cq.send_stream_data(sid, b"x" * 32, end_stream=True)
            _block_until(lambda: _backlog(st) >= 2 * burst)
            async with asyncio.timeout(10):
                while sink.fins < burst:
                    await asyncio.sleep(0.01)
            assert max(sink.fins_per_drain.values()) <= WORK, sink.fins_per_drain
    finally:
        server.close()
