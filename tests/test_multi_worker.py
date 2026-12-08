"""Servers running several picoquic workers on one port (Linux SO_REUSEPORT)."""
import asyncio
import os
import socket
import ssl
import struct
import sys

import pytest

from aiopquic.asyncio import _workers
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.server import serve, worker_count
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import (
    ConnectionTerminated, DatagramFrameReceived, HandshakeCompleted,
    StreamDataReceived, WebTransportNewStream,
)

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"  # the test certificate's name
ALPN = "hq-interop"
REPLY = 64 * 1024

pytestmark = [
    pytest.mark.skipif(not os.path.exists(CERT_FILE),
                       reason="picoquic certs not found"),
    pytest.mark.skipif(not sys.platform.startswith("linux"),
                       reason="SO_REUSEPORT load balancing is Linux-only"),
]


class Server(QuicConnectionProtocol):
    """Replies REPLY bytes to each finished stream; echoes datagrams."""

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            asyncio.get_running_loop().create_task(self._reply(event.stream_id))
        elif isinstance(event, DatagramFrameReceived):
            self._quic.send_datagram_frame(bytes(event.data))

    async def _reply(self, stream_id):
        data, offset = b"r" * REPLY, 0
        while offset < len(data):
            chunk = data[offset:offset + 65536]
            try:
                self._quic.send_stream_data(
                    stream_id, chunk, end_stream=offset + len(chunk) >= len(data))
            except BufferError:
                await asyncio.sleep(0.002)
                continue
            offset += len(chunk)


class Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.handshake = None
        self.pending = {}
        self.datagram = asyncio.get_running_loop().create_future()

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.handshake = event
        elif isinstance(event, StreamDataReceived):
            got, fut = self.pending.get(event.stream_id, (0, None))
            got += len(event.data)
            self.pending[event.stream_id] = (got, fut)
            if event.end_stream and fut is not None and not fut.done():
                fut.set_result(got)
        elif isinstance(event, DatagramFrameReceived):
            if not self.datagram.done():
                self.datagram.set_result(bytes(event.data))
        elif isinstance(event, ConnectionTerminated):
            error = ConnectionError(f"closed {event.error_code:#x}")
            for _, fut in self.pending.values():
                if fut is not None and not fut.done():
                    fut.set_exception(error)

    async def request(self, timeout=10):
        sid = self._quic.get_next_available_stream_id()
        fut = asyncio.get_running_loop().create_future()
        self.pending[sid] = (0, fut)
        self._quic.send_stream_data(sid, b"GET /x\r\n", end_stream=True)
        assert await asyncio.wait_for(fut, timeout) == REPLY


def _server_cfg(**kw):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN], **kw)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg(**kw):
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE, **kw)


def _recording(seen):
    """create_protocol that notes which worker accepted each connection."""
    def factory(conn, stream_handler=None):
        seen.append(id(conn._transport))
        return Server(conn, stream_handler=stream_handler)
    return factory


async def _fetch(port, cfg=None, *, datagram=False):
    async with connect("127.0.0.1", port, configuration=cfg or _client_cfg(),
                       create_protocol=Client) as client:
        await client.request()
        if datagram:
            client._quic.send_datagram_frame(b"ping")
            assert await asyncio.wait_for(client.datagram, 5) == b"ping"
        return client.handshake


async def test_connections_spread_across_workers():
    port, seen = next_port(), []
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_recording(seen), workers=2)
    try:
        assert len(server.transports) == 2
        for _ in range(24):
            await _fetch(port, datagram=True)
        assert set(seen) == {id(t) for t in server.transports}
    finally:
        server.close()


async def test_concurrent_clients_on_four_workers():
    port, seen = next_port(), []
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_recording(seen), workers=4)
    try:
        await asyncio.gather(*(_fetch(port) for _ in range(32)))
        assert len(seen) == 32
        assert len(set(seen)) >= 3
    finally:
        server.close()


async def test_ticket_resumes_on_another_worker(tmp_path):
    port, seen = next_port(), []
    tickets = str(tmp_path / "tickets.bin")
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_recording(seen), workers=2)
    try:
        first = await _fetch(port, _client_cfg(session_ticket_file=tickets))
        assert not first.session_resumed
        for _ in range(20):
            handshake = await _fetch(port, _client_cfg(session_ticket_file=tickets))
            if seen[-1] != seen[0]:
                assert handshake.session_resumed
                break
        else:
            pytest.fail("no connection reached the second worker")
    finally:
        server.close()


async def test_retry_with_workers():
    port, seen = next_port(), []
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_recording(seen), retry=True, workers=2)
    try:
        for _ in range(12):
            await _fetch(port)
        assert len(set(seen)) == 2
    finally:
        server.close()


async def test_single_worker_is_the_default():
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=Server)
    try:
        assert len(server.transports) == 1
        await _fetch(port)
    finally:
        server.close()


def test_worker_count_validation(monkeypatch):
    with pytest.raises(ValueError):
        worker_count(0, 4433)
    with pytest.raises(ValueError):
        worker_count(2, 0)
    assert worker_count(3, 4433) == 3
    monkeypatch.setattr(sys, "platform", "darwin")
    assert worker_count(3, 4433) == 1


def _fds_and_threads():
    return len(os.listdir("/proc/self/fd")), len(os.listdir("/proc/self/task"))


async def test_start_stop_releases_fds_and_threads():
    await _fetch_once_with(workers=1)
    before = _fds_and_threads()
    for _ in range(3):
        await _fetch_once_with(workers=3)
    for _ in range(40):
        if _fds_and_threads() <= before:
            break
        await asyncio.sleep(0.05)
    assert _fds_and_threads() <= before


async def _fetch_once_with(workers):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=Server, workers=workers)
    try:
        await _fetch(port)
    finally:
        server.close()


class _RebindingProxy:
    """UDP relay for one client whose server-facing address can change
    mid-connection: a new port as after a NAT rebinding, or a new IP too as
    when the client changes network."""

    def __init__(self, server_addr):
        self.server_addr = server_addr
        self.client_addr = None
        self.down = self.up = None
        self.any = "::1" if ":" in server_addr[0] else "127.0.0.1"

    async def start(self):
        proxy = self

        class Down(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                proxy.client_addr = addr
                proxy.up.sendto(data, proxy.server_addr)

        self.down, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Down, local_addr=(self.any, 0))
        await self.rebind()
        return self.down.get_extra_info("sockname")[1]

    async def rebind(self, host=None):
        proxy = self

        class Up(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if proxy.client_addr is not None:
                    proxy.down.sendto(data, proxy.client_addr)

        old = self.up
        self.up, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            Up, local_addr=(host or self.any, 0))
        if old is not None:
            old.close()

    def close(self):
        for t in (self.up, self.down):
            if t is not None:
                t.close()


# Each address change: the server-facing host of the proxy's next socket.
NEW_PORT = [None, None, None]
NEW_IP = ["127.0.0.2", "127.0.0.3", "127.0.0.4"]


async def _moving_client(server_addr, moves, **cfg):
    """Request, then move and request again for each of `moves`."""
    proxy = _RebindingProxy(server_addr)
    port = await proxy.start()
    try:
        async with connect(proxy.any, port, configuration=_client_cfg(**cfg),
                           create_protocol=Client) as client:
            await client.request()
            for host in moves:
                await proxy.rebind(host)
                await client.request(timeout=5)
    finally:
        proxy.close()


@pytest.mark.parametrize("moves", [NEW_PORT, NEW_IP], ids=["port", "ip"])
@pytest.mark.parametrize("retry", [False, True], ids=["", "retry"])
async def test_a_connection_outlives_address_changes(moves, retry):
    port, seen = next_port(), []
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_recording(seen), workers=3,
                         retry=retry)
    try:
        await asyncio.gather(*(_moving_client(("127.0.0.1", port), moves)
                               for _ in range(12)))
        assert len(seen) == 12
        assert len(set(seen)) >= 2
    finally:
        server.close()


@pytest.mark.parametrize("host, clients", [
    ("::1", ["::1"]), ("::", ["127.0.0.1", "::1"]),
    ("0.0.0.0", ["127.0.0.1"])])
async def test_address_changes_on_each_bound_address(host, clients):
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.bind(("::1", 0))
    except OSError:
        if "::1" in clients:
            pytest.skip("no IPv6 loopback")
    port = next_port()
    server = await serve(host, port, configuration=_server_cfg(),
                         create_protocol=Server, workers=3)
    try:
        await asyncio.gather(*(_moving_client((c, port), NEW_PORT)
                               for c in clients for _ in range(8)))
    finally:
        server.close()


async def test_every_start_numbers_the_workers_in_order():
    for _ in range(12):
        port = next_port()
        server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                             create_protocol=Server, workers=4)
        try:
            await asyncio.gather(*(_moving_client(("127.0.0.1", port), [None])
                                   for _ in range(8)))
        finally:
            server.close()


class _Pusher(QuicConnectionProtocol):
    """Sends 1 KB on one stream every 10 ms."""

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self._task = asyncio.get_running_loop().create_task(self._push())
        elif isinstance(event, ConnectionTerminated):
            self._task.cancel()

    async def _push(self):
        sid = self._quic.get_next_available_stream_id(is_unidirectional=True)
        while True:
            self._quic.send_stream_data(sid, b"p" * 1024)
            await asyncio.sleep(0.01)


class _Receiver(QuicConnectionProtocol):
    got = 0

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.got += len(event.data)


@pytest.mark.parametrize("host", [None, "127.0.0.2"], ids=["port", "ip"])
async def test_a_receive_only_client_with_keepalive_moves(host):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=_Pusher, workers=3)

    async def view():
        proxy = _RebindingProxy(("127.0.0.1", port))
        try:
            async with connect(
                    "127.0.0.1", await proxy.start(),
                    configuration=_client_cfg(keep_alive_interval=0.5),
                    create_protocol=_Receiver) as client:
                await _until(lambda: client.got > 4096)
                await proxy.rebind(host)
                await asyncio.sleep(0.1)
                before = client.got
                await _until(lambda: client.got > before + 65536)
        finally:
            proxy.close()

    try:
        await asyncio.gather(*(view() for _ in range(9)))
    finally:
        server.close()


def _worker_of(cid, workers, key):
    a, b = struct.unpack("!II", cid[:8])
    h = (a ^ key[0]) * key[1] & 0xffffffff
    h = (b ^ h) * key[2] & 0xffffffff
    return (h ^ h >> 16) % workers


async def test_connection_ids_name_their_worker_only_with_the_key(monkeypatch):
    keys, conns = [], []
    real = _workers._steering_filter
    monkeypatch.setattr(_workers, "_steering_filter",
                        lambda n, key: keys.append(key) or real(n, key))

    def factory(conn, stream_handler=None):
        conns.append(conn)
        return Server(conn, stream_handler=stream_handler)

    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=factory, workers=4)
    ids = []
    try:
        async def hold(n):
            async with connect("127.0.0.1", port, configuration=_client_cfg(),
                               create_protocol=Client) as client:
                await client.request()
                conn = conns[n]
                await _until(lambda: conn.connection_ids is not None)
                ids.append((server.transports.index(conn._transport),
                            conn.connection_ids["local"]))
        for n in range(40):
            await hold(n)
    finally:
        server.close()
    assert all(_worker_of(cid, 4, keys[0]) == w for w, cid in ids)
    assert len({w for w, _ in ids}) == 4
    other = keys[0][0] ^ 0x5bd1e995, keys[0][1], keys[0][2]
    assert sum(_worker_of(cid, 4, other) == w for w, cid in ids) < 30


async def test_without_the_filter_a_moved_client_survives_or_closes_fast(
        monkeypatch, caplog):
    """Shared by address only, another worker's stateless reset (shared seed)
    closes the connection promptly; it must never hang."""
    def refuse(*args):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(_workers, "_attach_filter", refuse)
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=Server, workers=2)
    try:
        assert "shared by address only" in caplog.text
        for _ in range(6):
            try:
                await _moving_client(("127.0.0.1", port), [None],
                                     idle_timeout=30)
            except ConnectionError:
                pass
    finally:
        server.close()


async def test_a_worker_slow_to_bind_leaves_the_port_unsteered(
        monkeypatch, caplog):
    class Slow:
        thread_ready = False

    monkeypatch.setattr(_workers, "_BIND_TIMEOUT", 0.01)
    monkeypatch.setattr(_workers, "_attach_filter",
                        lambda *args: pytest.fail("filter attached"))
    shared = _workers.SharedPort(2, "127.0.0.1", next_port())
    await shared.bound(Slow())
    shared.steer()
    assert "slow to bind" in caplog.text


async def _wt_session(port):
    async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                    ca_file=CA_FILE) as wt:
        stream = await wt.create_stream(bidir=False)
        wt.send_stream_data(stream, b"x" * 100)


async def _until(cond, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


async def test_webtransport_server_workers():
    port, seen = next_port(), []
    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=lambda s: seen.append(id(s._transport)),
        cert_file=CERT_FILE, key_file=KEY_FILE, workers=2)
    try:
        assert len(server.transports) == 2
        for _ in range(16):
            await _wt_session(port)
        await _until(lambda: len(seen) == 16)
        assert set(seen) == {id(t) for t in server.transports}
    finally:
        server.close()


async def test_dispatch_workers_serve_raw_and_webtransport():
    port, raw_seen, wt_seen = next_port(), [], []
    server = await serve_dispatch(
        "127.0.0.1", port, configuration=_server_cfg(),
        create_protocol=_recording(raw_seen), wt_path="/wt",
        wt_handler=lambda s: wt_seen.append(id(s._transport)), workers=2)
    try:
        assert len(server.transports) == 2
        for _ in range(16):
            await _fetch(port)
            await _wt_session(port)
        await _until(lambda: len(wt_seen) == 16)
        workers = {id(t) for t in server.transports}
        assert set(raw_seen) == workers
        assert set(wt_seen) == workers
    finally:
        server.close()


@pytest.mark.parametrize("serving", ["webtransport", "dispatch"])
@pytest.mark.parametrize("host", [None, "127.0.0.2"], ids=["port", "ip"])
async def test_a_webtransport_session_outlives_address_changes(serving, host):
    port, got = next_port(), []

    async def handler(session):
        async for event in session.events():
            if isinstance(event, WebTransportNewStream):
                got.append(b"".join(
                    [bytes(part.data) async for part
                     in session.receive_stream_data(event.stream_id)]))

    if serving == "webtransport":
        server = await serve_webtransport(
            "127.0.0.1", port, "/wt", handler=handler,
            cert_file=CERT_FILE, key_file=KEY_FILE, workers=3)
    else:
        server = await serve_dispatch(
            "127.0.0.1", port, configuration=_server_cfg(),
            create_protocol=Server, wt_path="/wt", wt_handler=handler,
            workers=3)

    async def move(n):
        proxy = _RebindingProxy(("127.0.0.1", port))
        try:
            async with connect_webtransport(
                    "127.0.0.1", await proxy.start(), "/wt", sni=SNI,
                    ca_file=CA_FILE) as wt:
                for step in (b"before", b"after"):
                    stream = await wt.create_stream(bidir=False)
                    text = b"%s %d." % (step, n)
                    wt.send_stream_data(stream, text, end_stream=True)
                    await _until(lambda: text in got)
                    if step == b"before":
                        await proxy.rebind(host)
        finally:
            proxy.close()

    try:
        await asyncio.gather(*(move(n) for n in range(9)))
    finally:
        server.close()
