"""A raw QUIC write to a stream picoquic has retired goes nowhere: its
bytes leave the TX backlog, its context is released, and streams that
share its chain or the connection's byte budget keep sending."""
import asyncio
import os
import time

import pytest

from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

try:
    from .test_loopback import ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI
    from ._ports import next_port
except ImportError:
    from test_loopback import ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI
    from _ports import next_port

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.path.exists(CERT_FILE),
                       reason="picoquic certs not found"),
]

BUDGET = 1 << 20


async def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not cond():
        await asyncio.sleep(0.005)
    return cond()


class _Pair:
    """A client connection, and the streams its server finished reading."""

    async def __aenter__(self):
        self.got = got = {}

        class Sink(QuicConnectionProtocol):
            def quic_event_received(self, event):
                if isinstance(event, StreamDataReceived):
                    buf, _ = got.get(event.stream_id, (b"", False))
                    got[event.stream_id] = (buf + bytes(event.data),
                                            event.end_stream)

        port = next_port()
        cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
        self.server = await serve(
            "127.0.0.1", port, configuration=cfg,
            create_protocol=lambda conn, stream_handler=None: Sink(conn))
        self._cm = connect("127.0.0.1", port, configuration=QuicConfiguration(
            is_client=True, alpn_protocols=[ALPN], server_name=SNI,
            cafile=CA_FILE, tx_max_queued_bytes=BUDGET))
        self.quic = (await self._cm.__aenter__())._quic
        return self

    async def __aexit__(self, *exc):
        await self._cm.__aexit__(*exc)
        self.server.close()

    def new_stream(self):
        return self.quic.get_next_available_stream_id(is_unidirectional=True)

    async def retired_stream(self, how):
        """A stream this side finished or reset, and picoquic retired."""
        sid = self.new_stream()
        self.quic.send_stream_data(sid, b"first", end_stream=how == "fin")
        if how == "reset":
            self.quic.reset_stream(sid, 0x10)
        assert await _until(lambda: self.quic.stream_released(sid)), "not retired"
        return sid

    async def arrives(self, sid, data):
        assert await _until(lambda: self.got.get(sid) == (data, True)), (
            f"stream {sid}: {self.got.get(sid)}")


@pytest.mark.parametrize("data,end_stream", [(b"x" * 1000, False), (b"", True)])
@pytest.mark.parametrize("how", ["fin", "reset"])
async def test_late_write_is_dropped_and_released(how, data, end_stream):
    async with _Pair() as p:
        sid = await p.retired_stream(how)
        owned = len(p.quic._sc_owned)
        for _ in range(3):
            p.quic.send_stream_data(sid, data, end_stream=end_stream)
            assert await _until(lambda: p.quic.stream_released(sid)), (
                f"still held: backlog {p.quic._tx_backlog()}")
            assert p.quic._tx_backlog() == 0
            assert len(p.quic._sc_owned) == owned


async def test_late_writes_leave_the_byte_budget_to_new_streams():
    async with _Pair() as p:
        for _ in range(2):
            sid = await p.retired_stream("reset")
            p.quic.send_stream_data(sid, b"x" * BUDGET)
        new = p.new_stream()
        await asyncio.wait_for(
            p.quic.send_stream_data_drained(new, b"new", end_stream=True), 5.0)
        await p.arrives(new, b"new")


async def test_late_write_in_a_chain_does_not_hold_its_streams():
    async with _Pair() as p:
        sid = await p.retired_stream("reset")
        p.quic.send_stream_data(sid, b"late", chain=7, order=0)
        new = p.new_stream()
        p.quic.send_stream_data(new, b"new", end_stream=True, chain=7, order=1)
        await p.arrives(new, b"new")
