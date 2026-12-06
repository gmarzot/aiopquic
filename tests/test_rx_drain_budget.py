"""One RX reader callback drains until the ring is empty or its budget is
spent, so stream teardown keeps pace with a loop that is busy elsewhere,
and a ring that never empties still hands the loop back."""
import asyncio
import os
import time

import pytest

import aiopquic.quic.connection as qc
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

BURST = 400      # short streams opened per busy loop turn
ROUNDS = 8


class _Sink(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fins = 0

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            self.fins += 1


def _backlog(transport) -> int:
    c = transport.counters
    return c["rx_event_ring_count_now"] + c["rx_overflow_depth_now"]


def _block_until(cond, limit=10.0) -> None:
    """Hold the loop, as a busy one does, until cond() holds."""
    deadline = time.monotonic() + limit
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.001)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.path.exists(CA_FILE), reason="picoquic certs not found")
async def test_teardown_keeps_pace_with_busy_loop(monkeypatch):
    # Room for every turn's events in one callback; the time budget has
    # its own test below.
    monkeypatch.setattr(qc, "RX_DRAIN_BUDGET_S", 10.0, raising=False)
    port = next_port()
    sinks: list[_Sink] = []

    def make_sink(*args, **kwargs):
        sinks.append(_Sink(*args, **kwargs))
        return sinks[-1]

    scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=scfg,
                         create_protocol=make_sink)
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=CA_FILE)
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            async with asyncio.timeout(10):
                while not sinks:
                    await asyncio.sleep(0.01)
            sink = sinks[0]
            sq = sink._quic
            st = sq._transport
            cq = client._quic
            sent = lag = backlog = 0
            for _ in range(ROUNDS):
                before = _backlog(st)
                for _ in range(BURST):
                    sid = cq.get_next_available_stream_id(is_unidirectional=True)
                    cq.send_stream_data(sid, b"x" * 32, end_stream=True)
                sent += BURST
                # Each stream lands as a FIN and a STREAM_DESTROY.
                _block_until(lambda: _backlog(st) >= before + 2 * BURST)
                # The next loop turn's poll sees the wake; its reader
                # callback runs once, after this task's step.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                lag = max(lag, sent - sink.fins)
                backlog = max(backlog, _backlog(st))
            # FINs and teardown are handled in the turn they arrive.
            assert lag <= BURST // 4, (lag, backlog)
            assert backlog <= BURST, (lag, backlog)
            async with asyncio.timeout(10):
                while sink.fins < sent or _backlog(st) or sq._stream_ctxs:
                    await asyncio.sleep(0.01)
            assert not sq._sc_owned
    finally:
        server.close()


class _FullRing:
    """A transport whose RX ring never empties."""

    def __init__(self, per_batch: int = 256):
        self.batches = 0
        self.per_batch = per_batch

    def drain_rx(self):
        self.batches += 1
        return [(0,)] * self.per_batch

    def release_batch(self):
        pass

    def rx_backlog(self):
        return 1


def test_drain_stops_at_batch_cap():
    t = _FullRing()
    qc.drain_and_route(t, lambda ev: None)
    assert t.batches == qc.RX_DRAIN_MAX_BATCHES


def test_drain_stops_at_time_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(qc, "_monotonic", lambda: clock[0])
    t = _FullRing()

    def route(ev):
        # Each batch costs 40% of the budget.
        clock[0] += qc.RX_DRAIN_BUDGET_S * 0.4 / t.per_batch

    qc.drain_and_route(t, route)
    assert t.batches == 3


def test_drain_stops_when_ring_empties():
    class _Two(_FullRing):
        def rx_backlog(self):
            return 0 if self.batches >= 2 else 1

    t = _Two()
    qc.drain_and_route(t, lambda ev: None)
    assert t.batches == 2
