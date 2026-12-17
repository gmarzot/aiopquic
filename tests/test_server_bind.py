"""Servers return with their sockets bound, or raise and leave nothing behind."""
import errno
import gc
import logging
import os
import socket
import ssl
import sys

import pytest

from aiopquic._binding import _transport
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.dispatch import serve_dispatch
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
LINUX = sys.platform.startswith("linux")

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


def _hold(address, port):
    """A plain UDP socket on (address, port), as another program would have."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    s = socket.socket(family, socket.SOCK_DGRAM)
    try:
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind((address, port))
    except BaseException:
        s.close()
        raise
    return s


def _has_ipv6():
    """Whether ::1 exists; [::] can bind on a host whose IPv6 is disabled."""
    try:
        _hold("::1", 0).close()
    except OSError:
        return False
    return True


IPV6 = _has_ipv6()
needs_ipv6 = pytest.mark.skipif(not IPV6, reason="no IPv6 on this host")
needs_linux = pytest.mark.skipif(not LINUX, reason="SO_REUSEPORT workers are Linux-only")
kinds = pytest.mark.parametrize("kind", ["quic", "wt", "dual"])


async def _wt_handler(session):
    pass


async def _serve(kind, host, port, *, workers=1, **cfg_kw):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN], **cfg_kw)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    if kind == "quic":
        return await serve(host, port, configuration=cfg, workers=workers)
    if kind == "wt":
        return await serve_webtransport(
            host, port, "/wt", handler=_wt_handler, cert_file=CERT_FILE,
            key_file=KEY_FILE, configuration=cfg, workers=workers)
    return await serve_dispatch(host, port, configuration=cfg, wt_path="/wt",
                                wt_handler=_wt_handler, workers=workers)


async def _connects(kind, host, port):
    """Complete a handshake over each transport the server offers."""
    if kind != "wt":
        cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                verify_mode=ssl.CERT_NONE, idle_timeout=5)
        async with connect(host, port, configuration=cfg):
            pass
    if kind != "quic":
        async with connect_webtransport(host, port, "/wt", sni="test.example.com",
                                        verify_peer=False):
            pass


def _assert_taken(address, port):
    with pytest.raises(OSError) as e:
        _hold(address, port).close()
    assert e.value.errno == errno.EADDRINUSE


def _fds():
    """Open descriptors, without the one that lists them."""
    fds = set()
    for name in os.listdir("/proc/self/fd" if LINUX else "/dev/fd"):
        try:
            os.fstat(int(name))
        except OSError:
            continue
        fds.add(int(name))
    return fds


def _threads():
    return len(os.listdir("/proc/self/task")) if LINUX else None


def _udp_ports(fds):
    ports = set()
    for fd in fds:
        try:
            with socket.socket(fileno=os.dup(fd)) as s:
                if s.type == socket.SOCK_DGRAM and s.family in (
                        socket.AF_INET, socket.AF_INET6):
                    ports.add(s.getsockname()[1])
        except OSError:
            pass
    return ports


@kinds
@pytest.mark.parametrize("host, held, named", [
    ("::", "127.0.0.1", "0.0.0.0"),
    ("::", "0.0.0.0", "0.0.0.0"),
    pytest.param("::", "::1", "[::]", marks=needs_ipv6),
    pytest.param("::", "::", "[::]", marks=needs_ipv6),
    ("0.0.0.0", "127.0.0.1", "0.0.0.0"),
    ("0.0.0.0", "0.0.0.0", "0.0.0.0"),
    ("127.0.0.1", "127.0.0.1", "127.0.0.1"),
])
async def test_busy_port_raises(kind, host, held, named, caplog):
    port = next_port()
    with _hold(held, port), caplog.at_level(logging.WARNING, logger="aiopquic"):
        with pytest.raises(OSError) as e:
            (await _serve(kind, host, port)).close()
    assert e.value.errno == errno.EADDRINUSE
    assert f"cannot bind {named}:{port}: " in str(e.value)
    assert not caplog.records


@needs_ipv6
async def test_busy_port_in_the_pinned_family_raises():
    port = next_port()
    with _hold("::1", port):
        with pytest.raises(OSError) as e:
            (await _serve("quic", "::", port, ip_family=socket.AF_INET6)).close()
        assert e.value.errno == errno.EADDRINUSE
        server = await _serve("quic", "::", port, ip_family=socket.AF_INET)
        try:
            await _connects("quic", "127.0.0.1", port)
        finally:
            server.close()


@kinds
async def test_second_server_raises_and_first_keeps_serving(kind):
    port = next_port()
    first = await _serve(kind, "::", port)
    try:
        with pytest.raises(OSError) as e:
            (await _serve(kind, "::", port)).close()
        assert e.value.errno == errno.EADDRINUSE
        await _connects(kind, "127.0.0.1", port)
    finally:
        first.close()


@kinds
@pytest.mark.parametrize("held, named", [
    ("127.0.0.1", "0.0.0.0"),
    pytest.param("::1", "[::]", marks=needs_ipv6),
])
async def test_port_taken_after_the_check_raises(kind, held, named, monkeypatch):
    """The network thread's own bind failure reaches the caller."""
    check, passed = _transport._bind_preflight, set()

    def pass_once(addrs, *args):
        if addrs[0] in passed:
            check(addrs, *args)
        passed.add(addrs[0])

    monkeypatch.setattr(_transport, "_bind_preflight", pass_once)
    gc.collect()    # an earlier test's transport takes its thread with it
    port, threads = next_port(), _threads()
    with _hold(held, port):
        with pytest.raises(OSError) as e:
            (await _serve(kind, "::", port)).close()
    assert e.value.errno == errno.EADDRINUSE
    assert f"cannot bind {named}:{port}: " in str(e.value)
    assert _threads() == threads


async def test_thread_failure_the_checks_cannot_explain_raises(monkeypatch):
    monkeypatch.setattr(_transport, "_bind_preflight", lambda *a: None)
    port = next_port()
    with _hold("127.0.0.1", port):
        with pytest.raises(OSError, match=f"cannot bind .*:{port}: ") as e:
            (await _serve("quic", "::", port)).close()
    assert e.value.errno


@kinds
async def test_failed_start_leaves_nothing_open(kind):
    port = next_port()
    gc.collect()
    fds, threads = _fds(), _threads()
    errors = []
    with _hold("127.0.0.1", port) as holder:
        for host in ("::", "0.0.0.0", "127.0.0.1") * 3:
            try:
                (await _serve(kind, host, port)).close()
            except OSError as exc:
                errors.append(exc)      # its traceback keeps the frames alive
        assert _fds() - {holder.fileno()} == fds
        assert _threads() == threads
    assert len(errors) == 9


@kinds
async def test_sockets_are_bound_on_return(kind):
    port = next_port()
    for _ in range(100):
        server = await _serve(kind, "::", port)
        try:
            if IPV6:
                _assert_taken("::1", port)
            _assert_taken("127.0.0.1", port)
        finally:
            server.close()


@kinds
async def test_dual_stack_restart_on_the_same_port(kind):
    port = next_port()
    for _ in range(5):
        server = await _serve(kind, "::", port)
        try:
            await _connects(kind, "127.0.0.1", port)
            if IPV6:
                await _connects(kind, "::1", port)
        finally:
            server.close()


@needs_linux
@kinds
async def test_workers_share_a_wildcard_port(kind):
    port = next_port()
    server = await _serve(kind, "::", port, workers=3)
    try:
        assert len(server.transports) == 3
        for _ in range(6):
            await _connects(kind, "127.0.0.1", port)
    finally:
        server.close()


@needs_linux
@kinds
async def test_workers_on_a_busy_port_raise(kind):
    port = next_port()
    gc.collect()
    with _hold("127.0.0.1", port):
        fds, threads = _fds(), _threads()
        with pytest.raises(OSError) as e:
            (await _serve(kind, "::", port, workers=3)).close()
        assert e.value.errno == errno.EADDRINUSE
        assert _fds() == fds
        assert _threads() == threads


async def test_host_without_ipv6_serves_ipv4(monkeypatch, caplog):
    monkeypatch.setattr(socket, "has_ipv6", False)
    port = next_port()
    with caplog.at_level(logging.WARNING, logger="aiopquic"):
        server = await _serve("quic", "::", port)
        try:
            await _connects("quic", "127.0.0.1", port)
            with pytest.raises(OSError) as e:
                (await _serve("quic", "::", port)).close()
            assert e.value.errno == errno.EADDRINUSE
        finally:
            server.close()
    assert not caplog.records


async def test_unusable_ipv6_warns_and_serves_ipv4(monkeypatch, caplog):
    monkeypatch.setattr(
        _transport, "_ipv6_bind_error",
        lambda *a: OSError(errno.EADDRNOTAVAIL, os.strerror(errno.EADDRNOTAVAIL)))
    port = next_port()
    with caplog.at_level(logging.WARNING, logger="aiopquic"):
        server = await _serve("quic", "::", port)
    try:
        await _connects("quic", "127.0.0.1", port)
    finally:
        server.close()
    assert any("using IPv4 only" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("host", ["::", "127.0.0.1"])
async def test_port_zero_serves_on_a_free_port(host):
    gc.collect()
    before = _fds()
    server = await _serve("quic", host, 0)
    try:
        (port,) = _udp_ports(_fds() - before)
        await _connects("quic", "127.0.0.1", port)
    finally:
        server.close()
