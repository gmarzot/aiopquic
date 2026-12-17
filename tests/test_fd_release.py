"""A stopped or dropped transport releases its wake fds."""
import asyncio
import gc
import os
import ssl
import stat
import sys
import weakref

import pytest

from aiopquic._binding._transport import TransportContext, _TRANSPORT_REGISTRY
from aiopquic.asyncio import _rxwatch
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
ALPN = "hq-interop"

needs_certs = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                 reason="picoquic certs not found")


def _wake_fds() -> int:
    """Open wake fds: eventfds on Linux, pipe ends elsewhere."""
    n = 0
    if sys.platform.startswith("linux"):
        for fd in os.listdir("/proc/self/fd"):
            try:
                if os.readlink(f"/proc/self/fd/{fd}") == "anon_inode:[eventfd]":
                    n += 1
            except OSError:
                pass
        return n
    for fd in os.listdir("/dev/fd"):
        try:
            if stat.S_ISFIFO(os.fstat(int(fd)).st_mode):
                n += 1
        except OSError:
            pass
    return n


def _threads() -> int | None:
    try:
        return len(os.listdir("/proc/self/task"))
    except OSError:
        return None


def _has_reader(loop, fd: int) -> bool:
    try:
        return loop._selector.get_key(fd).data[0] is not None
    except KeyError:
        return False


def _server_cfg():
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE)


def test_stop_releases_wake_fds_while_referenced():
    gc.collect()
    before = _wake_fds()
    held = []
    for _ in range(50):
        ctx = TransportContext()
        ctx.start(alpn="h3")
        ctx.stop()
        held.append(ctx)
    assert _wake_fds() == before
    assert all(ctx.eventfd == -1 for ctx in held)
    with pytest.raises(RuntimeError, match="stopped"):
        held[0].start(alpn="h3")
    fresh = TransportContext()
    assert fresh.eventfd >= 0
    fresh.start(alpn="h3")
    assert fresh.started
    fresh.stop()


@needs_certs
async def test_serve_connect_close_releases_wake_fds():
    kept = []

    def keep(conn, stream_handler=None):
        proto = QuicConnectionProtocol(conn, stream_handler=stream_handler)
        kept.append(proto)
        return proto

    gc.collect()
    before = _wake_fds()
    for _ in range(20):
        port = next_port()
        server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                             create_protocol=keep)
        try:
            async with connect("127.0.0.1", port, configuration=_client_cfg()):
                pass
        finally:
            server.close()
    assert len(kept) == 20
    gc.collect()
    assert _wake_fds() == before


@needs_certs
async def test_engine_close_removes_reader_before_fd_closes():
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg())
    fd = server._engine.eventfd
    loop = asyncio.get_running_loop()
    assert _has_reader(loop, fd)
    server._engine.close()
    assert not _has_reader(loop, fd)
    assert fd not in _rxwatch._by_fd


@needs_certs
def test_dropped_server_is_released_with_its_loop():
    refs = []

    async def drop_servers():
        for _ in range(5):
            server = await serve("127.0.0.1", next_port(),
                                 configuration=_server_cfg())
            refs.extend(weakref.ref(t) for t in server.transports)

    gc.collect()
    fds, threads = _wake_fds(), _threads()
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(drop_servers())
        # Linux counts one eventfd per server; elsewhere every pipe end.
        assert _wake_fds() >= fds + 5
    finally:
        loop.close()
    gc.collect()
    assert all(ref() is None for ref in refs)
    assert not any(t in refs for t in _TRANSPORT_REGISTRY)
    assert _wake_fds() == fds
    if threads is not None:
        assert _threads() <= threads
