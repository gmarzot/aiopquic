"""A GSO send stays within the largest UDP payload, whatever the packet size.

At each size below, as many packets as fit in 65535 bytes are more than the
kernel accepts in one send.
"""
import asyncio
import socket
import ssl
import sys

import pytest

from aiopquic._binding._transport import _send_length_max, _set_peer_packet_size
from aiopquic.asyncio.client import QuicClientEngine, connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

try:
    from ._ports import next_port
    from .test_pmtud import (
        ALPN, CERT_FILE, KEY_FILE, Client, _has_ipv6_loopback, _reach, pytestmark,
    )
except ImportError:
    from _ports import next_port
    from test_pmtud import (
        ALPN, CERT_FILE, KEY_FILE, Client, _has_ipv6_loopback, _reach, pytestmark,
    )

UDP_PAYLOAD_MAX = 65507     # over IPv4
TRANSFER = 30_000_000       # sent after the first full batch
IP_MTU = {"127.0.0.1": (socket.AF_INET, socket.IPPROTO_IP, 14, 28),
          "::1": (socket.AF_INET6, socket.IPPROTO_IPV6, 24, 48)}
CASES = [("127.0.0.1", mtu) for mtu in (1288, 1313, 1365, 1393, 1422, 1484, 1517)]
CASES.append(("::1", 1333))

pytestmark = [pytestmark, pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="UDP GSO is Linux only")]


class Sink(QuicConnectionProtocol):
    """Answers a stream's FIN."""

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            self._quic.send_stream_data(event.stream_id, b"ok", end_stream=True)


def _cfg(is_client):
    # Q1: bursts of up to a second of data, so a slow host fills a batch too.
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN], pmtud="required",
                            congestion_control_options="Q1")
    if is_client:
        cfg.verify_mode = ssl.CERT_NONE
    else:
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _loopback_mtu(host):
    family, level, option, _ = IP_MTU[host]
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.connect((host, 9))
        return sock.getsockopt(level, option)


@pytest.mark.parametrize("sockets", [0, 3], ids=["packet-loop", "client-loop"])
@pytest.mark.parametrize("host,mtu", CASES)
async def test_full_batch_within_udp_limit(host, mtu, sockets, monkeypatch):
    if host == "::1" and not _has_ipv6_loopback():
        pytest.skip("no IPv6 loopback")
    if _loopback_mtu(host) < mtu:
        pytest.skip(f"loopback MTU below {mtu}")
    monkeypatch.setenv("AIOPQUIC_SEND_LENGTH_MAX", "0")
    size = mtu - IP_MTU[host][3]
    full = UDP_PAYLOAD_MAX // size * size
    assert 65535 // size * size > UDP_PAYLOAD_MAX

    port = next_port()
    server = await serve(host, port, configuration=_cfg(False), create_protocol=Sink)
    _set_peer_packet_size(server.transports[0], size)
    engine = QuicClientEngine(sockets=sockets) if sockets else None
    try:
        async with connect(host, port, configuration=_cfg(True), create_protocol=Client,
                           engine=engine) as client:
            quic = client._quic
            await _reach(quic, send_mtu=size)
            sid = quic.get_next_available_stream_id()
            part = b"x" * 250_000
            rest = TRANSFER
            async with asyncio.timeout(60):
                while rest > 0:
                    await quic.send_stream_data_drained(sid, part)
                    if _send_length_max(quic._transport) >= full:
                        rest -= len(part)
                quic.send_stream_data(sid, b"", end_stream=True)
                await client.done
            assert _send_length_max(quic._transport) == full
    finally:
        server.close()
        if engine is not None:
            engine.close()
