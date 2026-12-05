"""Retry, cipher suite, key update, QUIC v2, resumption, 0-RTT and IPv6 over loopback."""
import asyncio
import glob
import json
import logging
import os
import socket
import ssl
import sys

import pytest

from aiopquic._binding._transport import _ipv6_usable
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QUIC_V1, QUIC_V2, QuicConfiguration
from aiopquic.quic.events import (
    ConnectionTerminated, HandshakeCompleted, StreamDataReceived,
)

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
ALPN = "hq-interop"
REPLY = 400 * 1024

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


class Server(QuicConnectionProtocol):
    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            asyncio.get_running_loop().create_task(self._reply(event.stream_id))

    async def _reply(self, stream_id):
        data, offset = b"r" * REPLY, 0
        while offset < len(data):
            chunk = data[offset:offset + 65536]
            try:
                self._quic.send_stream_data(stream_id, chunk,
                                            end_stream=offset + len(chunk) >= len(data))
            except BufferError:
                await asyncio.sleep(0.002)
                continue
            offset += len(chunk)


class Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.handshake = None
        self.received = 0
        self.done = asyncio.get_running_loop().create_future()

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.handshake = event
        elif isinstance(event, StreamDataReceived):
            self.received += len(event.data)
            if event.end_stream and not self.done.done():
                self.done.set_result(None)
        elif isinstance(event, ConnectionTerminated) and not self.done.done():
            self.done.set_exception(ConnectionError(f"closed {event.error_code:#x}"))


def _server_cfg(**kw):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN], **kw)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg(**kw):
    return QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE, **kw)


async def _fetch(host, port, cfg, *, early=False):
    """One request; returns the client's HandshakeCompleted."""
    async with connect(host, port, configuration=cfg, create_protocol=Client,
                       wait_connected=not early) as client:
        sid = client._quic.get_next_available_stream_id()
        client._quic.send_stream_data(sid, b"GET /x\r\n", end_stream=True)
        await asyncio.wait_for(client.done, 10)
        assert client.received == REPLY
        if client.handshake is None:
            await client.wait_connected()
        return client.handshake


def _qlog_events(qlog_dir):
    for path in glob.glob(os.path.join(qlog_dir, "*.client.qlog")):
        for event in json.load(open(path))["traces"][0]["events"]:
            yield event["name"].removeprefix("quic:"), event["data"]


def _packets(qlog_dir, name="packet_sent"):
    """(packet_type, header) of each client packet event called name."""
    return [(data.get("header", {}).get("packet_type"), data.get("header", {}))
            for ev, data in _qlog_events(qlog_dir) if ev == name]


async def test_retry(tmp_path):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=Server, retry=True)
    try:
        await _fetch("127.0.0.1", port, _client_cfg(qlog_dir=str(tmp_path)))
    finally:
        server.close()
    received = [kind for kind, _ in _packets(str(tmp_path), "packet_received")]
    assert "retry" in received


@pytest.mark.parametrize("server_suite,ok", [(0x1303, True), (0x1301, False)])
async def test_cipher_suite(server_suite, ok):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(cipher_suite=server_suite),
                         create_protocol=Server)
    try:
        if ok:
            await _fetch("127.0.0.1", port, _client_cfg(cipher_suite=0x1303))
        else:
            with pytest.raises(ConnectionError):
                await _fetch("127.0.0.1", port, _client_cfg(cipher_suite=0x1303))
    finally:
        server.close()


def test_cipher_suite_and_version_validation():
    with pytest.raises(ValueError):
        QuicConfiguration(cipher_suite=0x1304)
    with pytest.raises(ValueError):
        QuicConfiguration(supported_versions=[0xff00001d])


async def test_key_update(tmp_path):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(key_update_interval=64),
                         create_protocol=Server)
    try:
        await _fetch("127.0.0.1", port,
                     _client_cfg(key_update_interval=64, qlog_dir=str(tmp_path)))
    finally:
        server.close()
    phases = {h["key_phase"] for _, h in _packets(str(tmp_path)) if "key_phase" in h}
    assert phases >= {0, 1}


async def test_quic_v2(tmp_path):
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(), create_protocol=Server)
    try:
        await _fetch("127.0.0.1", port, _client_cfg(supported_versions=[QUIC_V2, QUIC_V1],
                                                    qlog_dir=str(tmp_path)))
    finally:
        server.close()
    # Client Initial in v1; the server answers in v2 (compatible negotiation).
    sent = {h["version"] for _, h in _packets(str(tmp_path)) if h.get("version")}
    received = {h["version"] for _, h in _packets(str(tmp_path), "packet_received")
                if h.get("version")}
    assert f"{QUIC_V1:08x}" in sent and f"{QUIC_V2:08x}" in received


async def test_resumption_and_zero_rtt(tmp_path):
    port = next_port()
    tickets = str(tmp_path / "tickets.bin")
    server = await serve("127.0.0.1", port, configuration=_server_cfg(), create_protocol=Server)
    try:
        first = await _fetch("127.0.0.1", port, _client_cfg(session_ticket_file=tickets))
        assert not first.session_resumed
        assert os.path.getsize(tickets) > 0
        qlog = tmp_path / "q"
        qlog.mkdir()
        second = await _fetch("127.0.0.1", port, _client_cfg(session_ticket_file=tickets,
                                                             qlog_dir=str(qlog)), early=True)
        assert second.session_resumed
    finally:
        server.close()
    sent = [kind for kind, _ in _packets(str(qlog))]
    assert "0RTT" in sent


@pytest.mark.skipif(not _ipv6_usable(), reason="no IPv6 on this host")
async def test_ipv6():
    port = next_port()
    server = await serve("::", port, configuration=_server_cfg(), create_protocol=Server)
    try:
        await _fetch("::1", port, _client_cfg())
        await _fetch("127.0.0.1", port, _client_cfg())
    finally:
        server.close()


@pytest.mark.skipif(not _ipv6_usable(), reason="no IPv6 on this host")
async def test_ipv6_port_conflict_falls_back_to_ipv4(caplog):
    port = next_port()
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as squatter:
        squatter.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        squatter.bind(("::", port))
        with caplog.at_level(logging.WARNING, logger="aiopquic"):
            server = await serve("::", port, configuration=_server_cfg(),
                                 create_protocol=Server)
        try:
            await _fetch("127.0.0.1", port, _client_cfg())
        finally:
            server.close()
    assert any("IPv6 bind" in r.getMessage() for r in caplog.records)


@pytest.mark.skipif(not _ipv6_usable(), reason="no IPv6 on this host")
async def test_ip_family_ipv4_leaves_ipv6_port_free():
    port = next_port()
    server = await serve("::", port, configuration=_server_cfg(ip_family=socket.AF_INET),
                         create_protocol=Server)
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe.bind(("::", port))
        await _fetch("127.0.0.1", port, _client_cfg())
    finally:
        server.close()


def _port_free(family, address, port):
    """Whether a UDP socket can still bind (address, port)."""
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        if family == socket.AF_INET6:
            probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        try:
            probe.bind((address, port))
        except OSError:
            return False
    return True


async def test_bind_ipv4_literal():
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(),
                         create_protocol=Server)
    try:
        await _fetch("127.0.0.1", port, _client_cfg())
        if _ipv6_usable():
            assert _port_free(socket.AF_INET6, "::", port)
        if sys.platform.startswith("linux"):
            assert _port_free(socket.AF_INET, "127.0.0.2", port)
    finally:
        server.close()


@pytest.mark.skipif(not _ipv6_usable(), reason="no IPv6 on this host")
async def test_bind_ipv6_literal():
    port = next_port()
    server = await serve("::1", port, configuration=_server_cfg(),
                         create_protocol=Server)
    try:
        await _fetch("::1", port, _client_cfg())
        assert _port_free(socket.AF_INET, "0.0.0.0", port)
    finally:
        server.close()


async def test_bind_ipv4_wildcard():
    port = next_port()
    server = await serve("0.0.0.0", port, configuration=_server_cfg(),
                         create_protocol=Server)
    try:
        await _fetch("127.0.0.1", port, _client_cfg())
        if _ipv6_usable():
            assert _port_free(socket.AF_INET6, "::", port)
    finally:
        server.close()


async def test_bind_hostname_one_address_per_family():
    port = next_port()
    families = {info[0] for info in socket.getaddrinfo(
        "localhost", None, type=socket.SOCK_DGRAM)}
    server = await serve("localhost", port, configuration=_server_cfg(),
                         create_protocol=Server)
    try:
        if socket.AF_INET in families:
            await _fetch("127.0.0.1", port, _client_cfg())
        if socket.AF_INET6 in families and _ipv6_usable():
            await _fetch("::1", port, _client_cfg())
    finally:
        server.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="127.0.0.2 is only configured on Linux")
async def test_bind_two_servers_one_port():
    port = next_port()
    first = await serve("127.0.0.1", port, configuration=_server_cfg(),
                        create_protocol=Server)
    try:
        second = await serve("127.0.0.2", port, configuration=_server_cfg(),
                             create_protocol=Server)
        try:
            await _fetch("127.0.0.1", port, _client_cfg())
            await _fetch("127.0.0.2", port, _client_cfg())
        finally:
            second.close()
    finally:
        first.close()


async def test_bind_failure_raises():
    port = next_port()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as squatter:
        squatter.bind(("127.0.0.1", port))
        with pytest.raises(OSError):
            await serve("127.0.0.1", port, configuration=_server_cfg(),
                        create_protocol=Server)
    with pytest.raises(OSError):
        await serve("no-such-host.invalid", port, configuration=_server_cfg(),
                    create_protocol=Server)
    with pytest.raises(ValueError):
        await serve("0.0.0.0", port,
                    configuration=_server_cfg(ip_family=socket.AF_INET6),
                    create_protocol=Server)


def test_ip_family_and_pmtud_validation():
    with pytest.raises(ValueError):
        QuicConfiguration(ip_family=socket.AF_UNIX)
    with pytest.raises(ValueError):
        QuicConfiguration(pmtud="always")


async def test_pmtud_delayed_sends_no_early_probe(tmp_path):
    """pmtud="delayed": a client that mostly receives sends no full-size probe."""
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_server_cfg(), create_protocol=Server)
    try:
        await _fetch("127.0.0.1", port, _client_cfg(pmtud="delayed", qlog_dir=str(tmp_path)))
    finally:
        server.close()
    probes = [h for kind, h in _packets(str(tmp_path)) if kind == "1RTT"
              and h.get("packet_size", 0) >= 1200]
    assert probes == []
