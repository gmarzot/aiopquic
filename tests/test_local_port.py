"""Local ports aiopquic picks itself. A dual-stack socket pair takes a free IPv4
port, which another program may hold on IPv6."""
import asyncio
import errno
import os
import resource
import socket
import ssl
import sys
import time

import pytest

from aiopquic._binding import _transport
from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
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
# Of the 28,232 ephemeral ports on Linux, 16,384 on macOS: one pick in seven,
# or in four, meets a held one.
HELD = 4000


def _hold_ipv6(port=0):
    s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind(("::1", port))
    except BaseException:
        s.close()
        raise
    return s


def _has_ipv6():
    try:
        _hold_ipv6().close()
    except OSError:
        return False
    return True


pytestmark = [
    pytest.mark.skipif(not os.path.exists(CERT_FILE),
                       reason="picoquic certs not found"),
    pytest.mark.skipif(not _has_ipv6(), reason="no IPv6 on this host"),
]


@pytest.fixture
def held_ports():
    """HELD ephemeral ports in use on IPv6 only."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = HELD + 1024
    if soft != resource.RLIM_INFINITY and soft < want:
        if hard != resource.RLIM_INFINITY and hard < want:
            pytest.skip(f"needs {want} descriptors")
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    held = []
    try:
        for _ in range(HELD):
            held.append(_hold_ipv6())
        yield
    finally:
        for s in held:
            s.close()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _running(transport):
    """Whether the network thread runs; picoquic flags it just after the bind."""
    deadline = time.monotonic() + 2
    while not transport.thread_ready and time.monotonic() < deadline:
        time.sleep(0.001)
    return transport.thread_ready


def _server_cfg():
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg():
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE, idle_timeout=5)


def test_every_client_start_finds_a_port(held_ports):
    for _ in range(100):
        transport = TransportContext()
        transport.start(is_client=True, alpn=ALPN)
        try:
            assert _running(transport)
        finally:
            transport.stop()


@pytest.mark.parametrize("kind", ["quic", "wt"])
async def test_every_connect_completes(held_ports, kind):
    port = next_port()
    if kind == "quic":
        server = await serve("127.0.0.1", port, configuration=_server_cfg())
    else:
        async def handler(session):
            pass
        server = await serve_webtransport(
            "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
            key_file=KEY_FILE)
    try:
        async with asyncio.timeout(60):
            for _ in range(40):
                if kind == "quic":
                    client = connect("127.0.0.1", port,
                                     configuration=_client_cfg())
                else:
                    client = connect_webtransport(
                        "127.0.0.1", port, "/wt", sni="test.example.com",
                        verify_peer=False)
                async with client:
                    pass
    finally:
        server.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="SO_REUSEPORT workers are Linux-only")
async def test_every_worker_starts(held_ports):
    for _ in range(20):
        server = await serve("::", next_port(), configuration=_server_cfg(),
                             workers=3)
        try:
            assert [_running(t) for t in server.transports] == [True] * 3
        finally:
            server.close()


def test_start_raises_when_no_port_is_found(held_ports, monkeypatch):
    monkeypatch.setattr(_transport, "_PORT_TRIES", 1)
    for _ in range(100):
        transport = TransportContext()
        try:
            transport.start(is_client=True, alpn=ALPN)
        except OSError as exc:
            assert exc.errno == errno.EADDRINUSE
            assert "no free local port in 1 tries" in str(exc)
            assert not transport.started and transport.eventfd == -1
            break
        transport.stop()
    else:
        pytest.fail("no start met a held port")


async def test_connect_from_a_busy_local_port_raises():
    port = next_port()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", port))
        with pytest.raises(OSError, match=f"cannot bind 0.0.0.0:{port}: ") as e:
            async with asyncio.timeout(10), connect(
                    "127.0.0.1", next_port(), local_port=port,
                    configuration=_client_cfg()):
                pass
    assert e.value.errno == errno.EADDRINUSE
