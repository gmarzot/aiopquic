"""QuicConfiguration.mtu_max caps the packet size of both ends of a path.

A build with AIOPQUIC_MAX_PACKET_SIZE of 9000 or more also runs the jumbo
tests: packets grow to the loopback path's 9000-byte limit. A UDP relay in the
test process records the datagram sizes on the wire, and can lose and reorder.
"""
import asyncio
import io
import os
import random
import ssl
import sys

import pytest

from aiopquic import versions
from aiopquic._binding._transport import MAX_PACKET_SIZE, TransportContext
from aiopquic.asyncio.client import QuicClientEngine, connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import (
    DatagramFrameReceived, WebTransportDatagramReceived, WebTransportNewStream,
    WebTransportStreamDataReceived,
)

try:
    from ._ports import next_port
    from .test_pmtud import (
        ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI, Client, Echo, Relay, _eventually,
        _fresh, _has_ipv6_loopback, _mtu, _reach, _send_all,
    )
except ImportError:
    from _ports import next_port
    from test_pmtud import (
        ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI, Client, Echo, Relay, _eventually,
        _fresh, _has_ipv6_loopback, _mtu, _reach, _send_all,
    )

PEER_DEFAULT = 1440   # the UDP payload picoquic accepts when mtu_max is unset
CAP = 1300
CAP_PAYLOAD = CAP - 28
JUMBO = 9000
JUMBO_PAYLOAD = JUMBO - 28

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")
jumbo_build = pytest.mark.skipif(
    MAX_PACKET_SIZE < JUMBO, reason="needs AIOPQUIC_MAX_PACKET_SIZE >= 9000")
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


def _cfg(is_client, mtu_max, pmtud="required", **kwargs):
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN],
                            pmtud=pmtud, mtu_max=mtu_max,
                            congestion_control_algorithm="newreno", **kwargs)
    if is_client:
        cfg.verify_mode = ssl.CERT_NONE
    else:
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


@pytest.fixture(autouse=True)
def _no_old_connections():
    Echo.last, Echo.all = None, []


async def _server_end():
    """The raw server's connection, once it reports its packet size."""
    await _eventually(lambda: Echo.last is not None and bool(_mtu(Echo.last._quic)))
    return Echo.last._quic


async def _relay(server_port, factory=Relay):
    port = next_port()
    _, relay = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: factory(server_port), local_addr=("127.0.0.1", port))
    return relay, port


async def _echo(client, size, limit=None):
    """Echo `size` random bytes; no sampled packet size exceeds `limit`."""
    quic = client._quic
    payload = os.urandom(size)
    sender = asyncio.create_task(
        _send_all(quic, quic.get_next_available_stream_id(), payload))
    async with asyncio.timeout(30):
        while not client.done.done():
            if limit is not None:
                assert _mtu(quic) <= limit
                assert _mtu(Echo.last._quic) <= limit
            await asyncio.sleep(0.002)
    await sender
    assert bytes(client.received) == payload


class WtEcho:
    """WebTransport handler: echoes bidi streams and datagrams."""

    def __init__(self):
        self.sessions = []

    async def __call__(self, session):
        self.sessions.append(session)
        tasks = []
        async for ev in session.events():
            if isinstance(ev, WebTransportNewStream):
                tasks.append(asyncio.create_task(self._stream(session, ev.stream_id)))
            elif isinstance(ev, WebTransportDatagramReceived):
                session.send_datagram_frame(bytes(ev.data))

    async def session(self):
        await _eventually(lambda: bool(self.sessions))
        return self.sessions[0]

    async def _stream(self, session, sid):
        await _wt_send(session, sid, await _wt_read(session, sid))


async def _wt_send(session, sid, data):
    for i in range(0, len(data), 65536):
        part = data[i:i + 65536]
        await session.send_stream_data_drained(
            sid, part, end_stream=i + len(part) == len(data))


async def _wt_read(session, sid):
    data = bytearray()
    async for ev in session.receive_stream_data(sid):
        assert isinstance(ev, WebTransportStreamDataReceived), ev
        data += ev.data
    return bytes(data)


async def _wt_echo(wt, size):
    payload = os.urandom(size)
    sid = await wt.create_stream(bidir=True)
    sender = asyncio.create_task(_wt_send(wt, sid, payload))
    async with asyncio.timeout(30):
        got = await _wt_read(wt, sid)
        await sender
    assert got == payload


# -- the setting -------------------------------------------------------------

def test_unset_by_default():
    assert QuicConfiguration().mtu_max is None
    assert MAX_PACKET_SIZE >= 1536


@pytest.mark.parametrize("value", [-1, 0, 1251])
def test_too_small_rejected(value):
    with pytest.raises(ValueError, match=f"{value} is below 1252"):
        QuicConfiguration(mtu_max=value)
    with pytest.raises(ValueError, match=f"{value} is below 1252"):
        TransportContext().start(alpn="h3", mtu_max=value)


def test_above_the_build_rejected():
    value = MAX_PACKET_SIZE + 1
    for start in (lambda: QuicConfiguration(mtu_max=value),
                  lambda: TransportContext().start(alpn="h3", mtu_max=value)):
        with pytest.raises(ValueError) as e:
            start()
        for part in (str(value), str(MAX_PACKET_SIZE), "AIOPQUIC_MAX_PACKET_SIZE"):
            assert part in str(e.value)


@pytest.mark.parametrize("value", [1252, 1500, MAX_PACKET_SIZE])
def test_supported_values_accepted(value):
    assert QuicConfiguration(mtu_max=value).mtu_max == value


def test_versions_names_a_larger_build():
    out = io.StringIO()
    versions.print_versions(file=out)
    line = f"max {MAX_PACKET_SIZE} bytes"
    assert (line in out.getvalue()) == (MAX_PACKET_SIZE != 1536)


# -- capping below the default -------------------------------------------------

@pytest.mark.parametrize("mtu_max,expect", [(None, PEER_DEFAULT), (CAP, CAP_PAYLOAD)])
async def test_raw_sizes(mtu_max, expect):
    server_port = next_port()
    server = await serve("127.0.0.1", server_port, configuration=_cfg(False, mtu_max),
                         create_protocol=Echo)
    relay, port = await _relay(server_port)
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, mtu_max),
                           create_protocol=Client) as client:
            await _server_end()
            await _echo(client, 2 * 1024 * 1024, limit=expect)
            await _reach(client._quic, send_mtu=expect)
            await _reach(await _server_end(), send_mtu=expect)
        assert relay.largest == {"client": expect, "server": expect}
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("mtu_max,expect", [(None, PEER_DEFAULT), (CAP, CAP_PAYLOAD)])
async def test_webtransport_sizes(mtu_max, expect):
    server_port, handler = next_port(), WtEcho()
    server = await serve_webtransport(
        "127.0.0.1", server_port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_cfg(False, mtu_max))
    relay, port = await _relay(server_port)
    try:
        async with connect_webtransport(
                "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                configuration=_cfg(True, mtu_max)) as wt:
            await _wt_echo(wt, 2 * 1024 * 1024)
            await _reach(wt, send_mtu=expect)
            await _reach(await handler.session(), send_mtu=expect)
        assert relay.largest == {"client": expect, "server": expect}
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("sockets", [0, pytest.param(3, marks=linux)])
async def test_client_engine_and_workers_apply_it(sockets):
    workers = 2 if sockets else 1
    server_port = next_port()
    server = await serve("127.0.0.1", server_port, configuration=_cfg(False, CAP),
                         create_protocol=Echo, workers=workers)
    engine = QuicClientEngine(sockets=sockets)
    cfg = _cfg(True, CAP)
    checked = asyncio.Barrier(6)

    async def one():
        async with connect("127.0.0.1", server_port, configuration=cfg,
                           create_protocol=Client, engine=engine) as client:
            await _reach(client._quic, send_mtu=CAP_PAYLOAD)
            await _echo_simple(client, 64 * 1024)
            await _eventually(lambda: [_mtu(e._quic) for e in Echo.all] == [CAP_PAYLOAD] * 6)
            await checked.wait()

    try:
        await asyncio.gather(*(one() for _ in range(6)))
    finally:
        engine.close()
        server.close()


async def _echo_simple(client, size):
    quic = client._quic
    payload = os.urandom(size)
    await _send_all(quic, quic.get_next_available_stream_id(), payload)
    await asyncio.wait_for(client.done, 15)
    assert bytes(client.received) == payload


async def test_dispatch_applies_it():
    port, handler = next_port(), WtEcho()
    server = await serve_dispatch(
        "127.0.0.1", port, configuration=_cfg(False, CAP), create_protocol=Echo,
        wt_path="/wt", wt_handler=handler)
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, CAP),
                           create_protocol=Client) as client:
            await _echo_simple(client, 64 * 1024)
            await _reach(await _server_end(), send_mtu=CAP_PAYLOAD)
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                                        configuration=_cfg(True, CAP)) as wt:
            await _wt_echo(wt, 64 * 1024)
            await _reach(await handler.session(), send_mtu=CAP_PAYLOAD)
    finally:
        server.close()


@linux
async def test_webtransport_workers_apply_it():
    port, handler = next_port(), WtEcho()
    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_cfg(False, CAP), workers=2)
    checked = asyncio.Barrier(6)

    async def one():
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                                        configuration=_cfg(True, CAP)) as wt:
            await _wt_echo(wt, 64 * 1024)
            await _reach(wt, send_mtu=CAP_PAYLOAD)
            await _eventually(
                lambda: [_mtu(s) for s in handler.sessions] == [CAP_PAYLOAD] * 6)
            await checked.wait()

    try:
        await asyncio.gather(*(one() for _ in range(6)))
    finally:
        server.close()


# -- jumbo packets -------------------------------------------------------------

@jumbo_build
async def test_jumbo_raw_streams():
    server_port = next_port()
    server = await serve("127.0.0.1", server_port, configuration=_cfg(False, JUMBO),
                         create_protocol=Echo)
    relay, port = await _relay(server_port)
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, JUMBO),
                           create_protocol=Client) as client:
            await _reach(client._quic, send_mtu=JUMBO_PAYLOAD)
            await _reach(await _server_end(), send_mtu=JUMBO_PAYLOAD)
            before = await _fresh(client._quic)
            await _echo(client, 8 * 1024 * 1024)
            after = await _fresh(client._quic)
            sent = after["packets_sent"] - before["packets_sent"]
            # At 1440 bytes 8 MiB takes about 6,000 packets.
            assert sent < 3000, (before, after)
        assert relay.largest == {"client": JUMBO_PAYLOAD, "server": JUMBO_PAYLOAD}
    finally:
        relay.transport.close()
        server.close()


@jumbo_build
@pytest.mark.parametrize("sockets", [0, pytest.param(3, marks=linux)])
async def test_jumbo_client_engine_receives(sockets):
    # `sockets` runs aiopquic's own client loop and its receive buffers.
    port = next_port()
    server = await serve("127.0.0.1", port, configuration=_cfg(False, JUMBO),
                         create_protocol=Echo)
    engine = QuicClientEngine(sockets=sockets)
    cfg = _cfg(True, JUMBO)
    checked = asyncio.Barrier(3)

    async def one():
        async with connect("127.0.0.1", port, configuration=cfg,
                           create_protocol=Client, engine=engine) as client:
            await _reach(client._quic, send_mtu=JUMBO_PAYLOAD)
            await _echo_simple(client, 2 * 1024 * 1024)
            await _eventually(lambda: [_mtu(e._quic) for e in Echo.all] == [JUMBO_PAYLOAD] * 3)
            await checked.wait()

    try:
        await asyncio.gather(*(one() for _ in range(3)))
    finally:
        engine.close()
        server.close()


@jumbo_build
@pytest.mark.skipif(not _has_ipv6_loopback(), reason="no IPv6 loopback")
async def test_jumbo_ipv6():
    port = next_port()
    server = await serve("::1", port, configuration=_cfg(False, JUMBO),
                         create_protocol=Echo)
    try:
        async with connect("::1", port, configuration=_cfg(True, JUMBO),
                           create_protocol=Client) as client:
            await _reach(client._quic, send_mtu=JUMBO - 48)
            await _echo_simple(client, 1024 * 1024)
    finally:
        server.close()


@jumbo_build
async def test_jumbo_webtransport_streams():
    server_port, handler = next_port(), WtEcho()
    server = await serve_webtransport(
        "127.0.0.1", server_port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_cfg(False, JUMBO))
    relay, port = await _relay(server_port)
    try:
        async with connect_webtransport(
                "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                configuration=_cfg(True, JUMBO)) as wt:
            await _reach(wt, send_mtu=JUMBO_PAYLOAD)
            await _reach(await handler.session(), send_mtu=JUMBO_PAYLOAD)
            await _wt_echo(wt, 8 * 1024 * 1024)
        assert relay.largest == {"client": JUMBO_PAYLOAD, "server": JUMBO_PAYLOAD}
    finally:
        relay.transport.close()
        server.close()


class DatagramEcho(Echo):
    def quic_event_received(self, event):
        if isinstance(event, DatagramFrameReceived):
            self._quic.send_datagram_frame(bytes(event.data))
        else:
            super().quic_event_received(event)


class DatagramClient(Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.datagrams = []

    def quic_event_received(self, event):
        if isinstance(event, DatagramFrameReceived):
            self.datagrams.append(bytes(event.data))
        else:
            super().quic_event_received(event)


async def _datagrams(send, received, size, want=20):
    """Datagrams of `size` bytes come back whole; some may be lost."""
    sent = set()
    async with asyncio.timeout(20):
        while len(received) < want:
            data = len(sent).to_bytes(4, "big") + os.urandom(size - 4)
            sent.add(data)
            send(data)
            await asyncio.sleep(0.005)
    assert set(received) <= sent
    assert {len(d) for d in received} == {size}


@jumbo_build
async def test_jumbo_raw_datagrams():
    size = 8000
    server_port = next_port()
    server = await serve(
        "127.0.0.1", server_port, create_protocol=DatagramEcho,
        configuration=_cfg(False, JUMBO, datagram_max_payload=size))
    relay, port = await _relay(server_port)
    try:
        async with connect(
                "127.0.0.1", port, create_protocol=DatagramClient,
                configuration=_cfg(True, JUMBO, datagram_max_payload=size)) as client:
            await _reach(client._quic, send_mtu=JUMBO_PAYLOAD)
            await _reach(await _server_end(), send_mtu=JUMBO_PAYLOAD)
            await _datagrams(client._quic.send_datagram_frame, client.datagrams, size)
    finally:
        relay.transport.close()
        server.close()


@jumbo_build
async def test_jumbo_webtransport_datagrams():
    port, handler = next_port(), WtEcho()
    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_cfg(False, JUMBO))
    try:
        async with connect_webtransport(
                "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                configuration=_cfg(True, JUMBO)) as wt:
            await _reach(wt, send_mtu=JUMBO_PAYLOAD)
            await _reach(await handler.session(), send_mtu=JUMBO_PAYLOAD)
            received = []

            async def read():
                async for ev in wt.events():
                    if isinstance(ev, WebTransportDatagramReceived):
                        received.append(bytes(ev.data))

            reader = asyncio.create_task(read())
            await _datagrams(wt.send_datagram_frame, received, wt.max_datagram_payload())
            reader.cancel()
    finally:
        server.close()


@jumbo_build
@pytest.mark.parametrize("client_mtu,server_mtu", [(JUMBO, None), (None, JUMBO)])
@pytest.mark.parametrize("wt", [False, True], ids=["raw", "wt"])
async def test_one_end_unset(client_mtu, server_mtu, wt):
    # Each end sends up to the UDP payload its peer advertised and no more.
    client_sends, server_sends = server_mtu or PEER_DEFAULT, client_mtu or PEER_DEFAULT
    server_port, handler = next_port(), WtEcho()
    if wt:
        server = await serve_webtransport(
            "127.0.0.1", server_port, "/wt", handler=handler, cert_file=CERT_FILE,
            key_file=KEY_FILE, configuration=_cfg(False, server_mtu))
    else:
        server = await serve("127.0.0.1", server_port, create_protocol=Echo,
                             configuration=_cfg(False, server_mtu))
    relay, port = await _relay(server_port)
    try:
        if wt:
            async with connect_webtransport(
                    "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                    configuration=_cfg(True, client_mtu)) as session:
                await _reach(session, send_mtu=client_sends)
                await _reach(await handler.session(), send_mtu=server_sends)
                await _wt_echo(session, 2 * 1024 * 1024)
        else:
            async with connect("127.0.0.1", port, configuration=_cfg(True, client_mtu),
                               create_protocol=Client) as client:
                await _reach(client._quic, send_mtu=client_sends)
                await _reach(await _server_end(), send_mtu=server_sends)
                await _echo_simple(client, 2 * 1024 * 1024)
        assert relay.largest == {"client": client_sends, "server": server_sends}
    finally:
        relay.transport.close()
        server.close()


class LossyRelay(Relay):
    """Once `impaired`, loses 2% of datagrams and delivers 5% of them late."""

    def __init__(self, server_port):
        super().__init__(server_port)
        self.impaired = False
        self.rng = random.Random(1)
        self.lost = self.late = 0

    def datagram_received(self, data, addr):
        if self.impaired:
            r = self.rng.random()
            if r < 0.02:
                self.lost += len(data) > PEER_DEFAULT
                return
            if r < 0.07:
                self.late += len(data) > PEER_DEFAULT
                asyncio.get_running_loop().call_later(
                    0.003, super().datagram_received, data, addr)
                return
        super().datagram_received(data, addr)


@jumbo_build
@pytest.mark.parametrize("wt", [False, True], ids=["raw", "wt"])
async def test_jumbo_loss_and_reordering(wt):
    server_port, handler = next_port(), WtEcho()
    if wt:
        server = await serve_webtransport(
            "127.0.0.1", server_port, "/wt", handler=handler, cert_file=CERT_FILE,
            key_file=KEY_FILE, configuration=_cfg(False, JUMBO))
    else:
        server = await serve("127.0.0.1", server_port, create_protocol=Echo,
                             configuration=_cfg(False, JUMBO))
    relay, port = await _relay(server_port, LossyRelay)
    size = 4 * 1024 * 1024
    try:
        if wt:
            async with connect_webtransport(
                    "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                    configuration=_cfg(True, JUMBO)) as session:
                await _reach(session, send_mtu=JUMBO_PAYLOAD)
                await _reach(await handler.session(), send_mtu=JUMBO_PAYLOAD)
                relay.impaired = True
                await _wt_echo(session, size)
        else:
            async with connect("127.0.0.1", port, configuration=_cfg(True, JUMBO),
                               create_protocol=Client) as client:
                await _reach(client._quic, send_mtu=JUMBO_PAYLOAD)
                await _reach(await _server_end(), send_mtu=JUMBO_PAYLOAD)
                relay.impaired = True
                await _echo(client, size)
        assert relay.lost > 0 and relay.late > 0, (relay.lost, relay.late)
    finally:
        relay.transport.close()
        server.close()


@jumbo_build
async def test_jumbo_setting_on_a_1500_byte_path():
    # The probes of 8972 and 1500 bytes are lost; packets settle at 1400.
    server_port = next_port()
    server = await serve("127.0.0.1", server_port, configuration=_cfg(False, JUMBO),
                         create_protocol=Echo)
    relay, port = await _relay(server_port, lambda p: Relay(p, 1500))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, JUMBO),
                           create_protocol=Client) as client:
            await _reach(client._quic, send_mtu=1400, mtu_probe_sent=False)
            await _echo_simple(client, 1024 * 1024)
        assert set(relay.dropped["client"]) == {JUMBO_PAYLOAD, 1500}
    finally:
        relay.transport.close()
        server.close()
