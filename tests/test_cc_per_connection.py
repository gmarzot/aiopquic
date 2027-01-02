"""Per-connection congestion control set on an open connection, over raw
QUIC and WebTransport, read back from picoquic."""
import asyncio
import os
from collections import deque

import pytest

from aiopquic._binding._transport import (
    _cc_algorithm, _cc_options, _path0_cwin, _wt_cc_algorithm, _wt_cc_options,
    _wt_path0_cwin,
)
from aiopquic.asyncio import QuicConnectionProtocol, connect, serve
from aiopquic.asyncio.webtransport import (
    WebTransportNewStream, WebTransportStreamDataReceived, connect_webtransport,
    serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

from ._ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"
ALPN = "hq-interop"
CWIN_INITIAL = 10 * 1536            # PICOQUIC_CWIN_INITIAL
CHUNK = 64 * 1024
TRANSFER = 64 << 20
DELAY = 0.01

pytestmark = pytest.mark.skipif(
    not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)),
    reason="picoquic certs not found",
)


async def _until(cond, timeout=10.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.001)


async def _send(conn, sid, total):
    chunk = b"x" * CHUNK
    for _ in range(total // CHUNK - 1):
        await conn.send_stream_data_drained(sid, chunk)
    await conn.send_stream_data_drained(sid, chunk, end_stream=True)


class _SteadyLink(asyncio.DatagramProtocol):
    """Passes datagrams on in order, DELAY after they came, so the RTT does
    not follow the load of the machine. Holds them all while paused."""

    def __init__(self, server_port):
        self.server, self.client = ("127.0.0.1", server_port), None
        self.queue = deque()
        self.paused = False

    def connection_made(self, transport):
        self.transport = transport
        self.loop = asyncio.get_running_loop()

    def connection_lost(self, exc):
        self.paused = True

    def datagram_received(self, data, addr):
        to = self.client
        if addr[1] != self.server[1]:
            self.client, to = addr, self.server
        self.queue.append((self.loop.time() + DELAY, data, to))
        if len(self.queue) == 1:
            self.loop.call_at(self.queue[0][0], self._forward)

    def resume(self):
        self.paused = False
        self._forward()

    def _forward(self):
        if self.paused:
            return
        now = self.loop.time()
        while self.queue and self.queue[0][0] <= now:
            _, data, to = self.queue.popleft()
            self.transport.sendto(data, to)
        if self.queue:
            self.loop.call_at(self.queue[0][0], self._forward)


async def _open_link(server_port):
    """A link to the server, and its port."""
    transport, link = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: _SteadyLink(server_port), local_addr=("127.0.0.1", 0))
    return link, transport.get_extra_info("sockname")[1]


async def _switch_mid_transfer(conn, transport, read_alg, read_cwin, received,
                               sent, link):
    """Wait for the window to grow under bbr, switch to c4, and return path
    0's window as the switch left it and its lowest in the RTTs after, both
    read by the worker. The first acks c4 sees are late, a delay signal
    before it has measured the path."""
    await _until(lambda: read_cwin() > 16 * CWIN_INITIAL or sent.done())
    assert not sent.done(), "transfer ended before the window grew"
    assert read_alg() == "bbr"
    assert received() < TRANSFER
    link.paused = True
    await asyncio.sleep(DELAY)
    applied = transport.counters["cc_applied"]
    assert conn.set_congestion_control_algorithm("c4") == 0
    await _until(lambda: transport.counters["cc_applied"] > applied)
    assert read_alg() == "c4"
    await asyncio.sleep(2 * DELAY)
    link.resume()
    await _until(lambda: not transport.counters["cc_watching"])
    assert not sent.done(), "transfer ended while the window was watched"
    c = transport.counters
    return c["cc_applied_cwin"], c["cc_applied_min_cwin"]


class _Sink(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.received = 0

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.received += len(event.data)


class _Quic:
    """A raw QUIC client connection to a counting server."""

    def __init__(self, steady=False):
        self.servers = []
        self.steady, self.link = steady, None

    async def __aenter__(self):
        port = next_port()

        def _make(conn, stream_handler=None):
            proto = _Sink(conn, stream_handler=stream_handler)
            self.servers.append(proto)
            return proto

        scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
        scfg.load_cert_chain(CERT_FILE, KEY_FILE)
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=CA_FILE)
        self._server = await serve("127.0.0.1", port, configuration=scfg,
                                   create_protocol=_make)
        if self.steady:
            self.link, port = await _open_link(port)
        self._client_cm = connect("127.0.0.1", port, configuration=ccfg)
        self.client = await self._client_cm.__aenter__()
        return self

    async def __aexit__(self, *exc):
        try:
            await self._client_cm.__aexit__(*exc)
        finally:
            self._server.close()
            if self.link:
                self.link.transport.close()

    @property
    def conn(self):
        return self.client._quic

    def received(self):
        return self.servers[0].received if self.servers else 0


async def test_quic_set_reads_back():
    async with _Quic() as q:
        ptr = q.conn._cnx_ptr
        assert _cc_algorithm(ptr) == "bbr"
        assert q.conn.set_congestion_control_algorithm("cubic") == 0
        await _until(lambda: _cc_algorithm(ptr) == "cubic", 2.0)
        assert _cc_options(ptr) is None


async def test_quic_set_with_options():
    async with _Quic() as q:
        ptr = q.conn._cnx_ptr
        assert q.conn.set_congestion_control_algorithm("bbr1", "Q0.02") == 0
        await _until(lambda: _cc_algorithm(ptr) == "bbr1", 2.0)
        assert _cc_options(ptr) == "Q0.02"
        assert q.conn.set_congestion_control_algorithm("bbr", "Q0.02") == 0
        await _until(lambda: _cc_algorithm(ptr) == "bbr", 2.0)
        assert _cc_options(ptr) == "Q0.02"


async def test_quic_switch_keeps_window():
    async with _Quic(steady=True) as q:
        ptr = q.conn._cnx_ptr
        sid = q.conn.get_next_available_stream_id()
        sent = asyncio.ensure_future(_send(q.conn, sid, TRANSFER))
        try:
            cwin, low = await _switch_mid_transfer(
                q.conn, q.conn._transport, lambda: _cc_algorithm(ptr),
                lambda: _path0_cwin(ptr), q.received, sent, q.link)
            assert cwin > 2 * CWIN_INITIAL
            assert low > 2 * CWIN_INITIAL, f"window fell to {low} after the switch"
            await asyncio.wait_for(sent, 30.0)
            await _until(lambda: q.received() == TRANSFER, 30.0)
        finally:
            sent.cancel()
        assert _cc_algorithm(ptr) == "c4"


@pytest.mark.parametrize("name, options", [
    ("BBR", None), ("bbr2", None), ("", None), (None, None), (5, None),
    ("bbr", 5), ("bbr", "Q\0"),
])
async def test_quic_rejects_bad_name_or_options(name, options):
    async with _Quic() as q:
        with pytest.raises(ValueError):
            q.conn.set_congestion_control_algorithm(name, options)
        assert _cc_algorithm(q.conn._cnx_ptr) == "bbr"


async def test_quic_closed_raises():
    async with _Quic() as q:
        conn = q.conn
    with pytest.raises(ConnectionError):
        conn.set_congestion_control_algorithm("c4")


class _WT:
    """A WebTransport client session to a server that counts one stream."""

    def __init__(self, steady=False):
        self.total = 0
        self.steady, self.link = steady, None

    async def __aenter__(self):
        port = next_port()
        self._accepted = asyncio.get_running_loop().create_future()
        self._tasks = []

        async def _count(session, sid):
            async for ev in session.receive_stream_data(sid):
                if isinstance(ev, WebTransportStreamDataReceived):
                    self.total += len(ev.data)

        async def _recv(session):
            async for ev in session.events():
                if isinstance(ev, WebTransportNewStream):
                    self._tasks.append(asyncio.ensure_future(
                        _count(session, ev.stream_id)))

        def handler(session):
            if not self._accepted.done():
                self._accepted.set_result(session)
                self._tasks.append(asyncio.ensure_future(_recv(session)))

        self._server = await serve_webtransport(
            "127.0.0.1", port, "/wt", handler=handler,
            cert_file=CERT_FILE, key_file=KEY_FILE,
            configuration=QuicConfiguration(is_client=False))
        if self.steady:
            self.link, port = await _open_link(port)
        self._cm = connect_webtransport(
            "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
            configuration=QuicConfiguration(is_client=True))
        self.session = await self._cm.__aenter__()
        self.peer = await asyncio.wait_for(self._accepted, 3.0)
        return self

    async def __aexit__(self, *exc):
        try:
            await self._cm.__aexit__(*exc)
        finally:
            for t in self._tasks:
                t.cancel()
            self._server.close()
            if self.link:
                self.link.transport.close()

    def received(self):
        return self.total


async def test_wt_set_reads_back_both_sides():
    async with _WT() as w:
        assert _wt_cc_algorithm(w.session._state) == "bbr"
        assert w.session.set_congestion_control_algorithm("cubic") == 0
        await _until(lambda: _wt_cc_algorithm(w.session._state) == "cubic", 2.0)
        assert w.peer.set_congestion_control_algorithm("bbr1", "Q0.02") == 0
        await _until(lambda: _wt_cc_algorithm(w.peer._state) == "bbr1", 2.0)
        assert _wt_cc_options(w.peer._state) == "Q0.02"


async def test_wt_switch_keeps_window():
    async with _WT(steady=True) as w:
        st = w.session._state
        sid = await w.session.create_stream(bidir=False)
        sent = asyncio.ensure_future(_send(w.session, sid, TRANSFER))
        try:
            cwin, low = await _switch_mid_transfer(
                w.session, w.session.transport, lambda: _wt_cc_algorithm(st),
                lambda: _wt_path0_cwin(st), w.received, sent, w.link)
            assert cwin > 2 * CWIN_INITIAL
            assert low > 2 * CWIN_INITIAL, f"window fell to {low} after the switch"
            await asyncio.wait_for(sent, 30.0)
            await _until(lambda: w.received() == TRANSFER, 30.0)
        finally:
            sent.cancel()
        assert _wt_cc_algorithm(st) == "c4"


async def test_wt_rejects_unknown_name():
    async with _WT() as w:
        with pytest.raises(ValueError):
            w.session.set_congestion_control_algorithm("bbr2")
        assert _wt_cc_algorithm(w.session._state) == "bbr"


async def test_wt_closed_raises():
    async with _WT() as w:
        session = w.session
    with pytest.raises(ConnectionError):
        session.set_congestion_control_algorithm("c4")
