"""Packet size: path_quality() reports it; pmtud and mtu_max steer discovery.

Paths start at 1252 bytes of UDP payload on IPv4 and grow only when an MTU
probe is acked. A UDP relay in the test process stands in for a path with a
small MTU: it drops datagrams too large for it, as a router would, and
records the sizes it forwards, which is what went on the wire.
"""
import asyncio
import os
import ssl

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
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
IPV4_OVERHEAD = 28
START = 1252        # picoquic's first packet size on IPv4, UDP payload
PEER_DEFAULT = 1440  # picoquic's default max_udp_payload_size

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


def _cfg(is_client, pmtud="basic", mtu_max=None, cc="newreno"):
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN],
                            pmtud=pmtud, mtu_max=mtu_max,
                            congestion_control_algorithm=cc)
    if is_client:
        cfg.verify_mode = ssl.CERT_NONE
    else:
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


class Echo(QuicConnectionProtocol):
    """Echoes each stream back; keeps the last instance for its path_quality."""

    last = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Echo.last = self
        self._out = {}

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self._out.setdefault(event.stream_id, bytearray()).extend(event.data)
            if event.end_stream:
                data = bytes(self._out.pop(event.stream_id))
                asyncio.get_running_loop().create_task(
                    _send_all(self._quic, event.stream_id, data))


class Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.received = bytearray()
        self.done = asyncio.get_running_loop().create_future()

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.received.extend(event.data)
            if event.end_stream and not self.done.done():
                self.done.set_result(None)


async def _send_all(quic, sid, data, chunk=64 * 1024):
    offset = 0
    while offset < len(data):
        part = data[offset:offset + chunk]
        fin = offset + len(part) >= len(data)
        try:
            quic.send_stream_data(sid, part, end_stream=fin)
        except BufferError:
            await asyncio.sleep(0.002)
            continue
        offset += len(part)


class Relay(asyncio.DatagramProtocol):
    """One client to the server; drops datagrams over `path_mtu` IP bytes."""

    def __init__(self, server_port, path_mtu=None):
        self.server_port = server_port
        self.path_mtu = path_mtu
        self.client = None
        self.largest = {"client": 0, "server": 0}
        self.dropped = {"client": [], "server": []}

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        side = "server" if addr[1] == self.server_port else "client"
        if side == "client":
            self.client = addr
        if (self.path_mtu is not None
                and len(data) + IPV4_OVERHEAD > self.path_mtu):
            self.dropped[side].append(len(data))
            return
        self.largest[side] = max(self.largest[side], len(data))
        dst = self.client if side == "server" else ("127.0.0.1", self.server_port)
        if dst is not None:
            self.transport.sendto(data, dst)


async def _eventually(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def _mtu(conn):
    return conn.path_quality().get("send_mtu")


async def _reach(conn, **want):
    """(path_quality, seconds) once its values match `want`."""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await _eventually(lambda: all(conn.path_quality().get(k) == v
                                  for k, v in want.items()))
    return conn.path_quality(), loop.time() - t0


async def _fresh(conn):
    """A path_quality taken after this call."""
    t = conn.path_quality()["time_us"]
    await _eventually(lambda: conn.path_quality()["time_us"] > t)
    return conn.path_quality()


async def _server(scfg, path_mtu=None):
    server_port, relay_port = next_port(), next_port()
    Echo.last = None
    server = await serve("127.0.0.1", server_port, configuration=scfg,
                         create_protocol=Echo)
    _, relay = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Relay(server_port, path_mtu), local_addr=("127.0.0.1", relay_port))
    return server, relay, relay_port


# -- configuration ---------------------------------------------------------

def test_defaults_unchanged():
    cfg = QuicConfiguration()
    assert cfg.pmtud == "basic"
    assert cfg.mtu_max is None


@pytest.mark.parametrize("policy", ["basic", "required", "delayed", "blocked"])
def test_pmtud_policies_accepted(policy):
    assert QuicConfiguration(pmtud=policy).pmtud == policy


@pytest.mark.parametrize("policy", ["Required", "probe", "", None])
def test_pmtud_unknown_rejected(policy):
    with pytest.raises(ValueError):
        QuicConfiguration(pmtud=policy)


@pytest.mark.parametrize("value", [1280, 1500, 1536])
def test_mtu_max_accepted(value):
    assert QuicConfiguration(mtu_max=value).mtu_max == value


@pytest.mark.parametrize("value", [0, 1252, 1279, 1537, 9000, 1400.0, "1400", True])
def test_mtu_max_invalid_rejected(value):
    with pytest.raises(ValueError):
        QuicConfiguration(mtu_max=value)


def test_start_rejects_mtu_max_out_of_range():
    ctx = TransportContext()
    with pytest.raises(ValueError):
        ctx.start(alpn="h3", mtu_max=1279)
    assert not ctx.started
    ctx.start(alpn="h3", mtu_max=1280)
    try:
        assert ctx.started
    finally:
        ctx.stop()


# -- raw QUIC on loopback --------------------------------------------------

@pytest.mark.parametrize("policy", ["basic", "required", "blocked"])
async def test_send_mtu_starts_at_ipv4_initial_size(policy):
    server, relay, port = await _server(_cfg(False, policy))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, policy)) as client:
            # The READY snapshot, taken before any probe could be acked.
            q = client._quic.path_quality()
            assert q["send_mtu"] == START, q
            assert q["send_mtu_max_tried"] == 0, q
    finally:
        relay.transport.close()
        server.close()


async def test_required_grows_after_handshake_both_ends():
    server, relay, port = await _server(_cfg(False, "required"))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required")) as client:
            quic = client._quic
            await _eventually(lambda: _mtu(quic) == PEER_DEFAULT)
            await _eventually(
                lambda: Echo.last is not None and _mtu(Echo.last._quic) == PEER_DEFAULT)
            assert not quic.path_quality()["mtu_probe_sent"]
        assert relay.largest == {"client": PEER_DEFAULT, "server": PEER_DEFAULT}
    finally:
        relay.transport.close()
        server.close()


async def test_blocked_keeps_start_size_with_data():
    server, relay, port = await _server(_cfg(False, "blocked"))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "blocked"),
                           create_protocol=Client) as client:
            quic = client._quic
            payload = os.urandom(1024 * 1024)
            await _send_all(quic, quic.get_next_available_stream_id(), payload)
            await asyncio.wait_for(client.done, 10)
            assert bytes(client.received) == payload
            q = await _fresh(quic)
            assert (q["send_mtu"], q["send_mtu_max_tried"], q["mtu_probe_sent"]) \
                == (START, 0, False), q
        assert relay.largest == {"client": START, "server": START}
    finally:
        relay.transport.close()
        server.close()


async def test_basic_idle_connection_probes():
    # With nothing to send after the handshake, "basic" probes on its own.
    server, relay, port = await _server(_cfg(False))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True)) as client:
            await _eventually(lambda: _mtu(client._quic) == PEER_DEFAULT)
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("policy", ["basic", "required"])
async def test_busy_sender(policy):
    # Data queued before the handshake completes keeps the sender busy from
    # its first 1-RTT packet. "basic" then probes only once the sender runs
    # dry, which depends on how fast this process produces: printed, not
    # asserted.
    server, relay, port = await _server(_cfg(False, policy))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, policy),
                           create_protocol=Client, wait_connected=False) as client:
            quic = client._quic
            sid = quic.get_next_available_stream_id()
            payload = os.urandom(8 * 1024 * 1024)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            sizes = []
            sender = loop.create_task(_send_all(quic, sid, payload))
            while not client.done.done() and loop.time() - t0 < 20:
                q = quic.path_quality()
                if q:
                    sizes.append((round(loop.time() - t0, 3), q["send_mtu"],
                                  q["bytes_sent"]))
                await asyncio.sleep(0.005)
            await sender
            await asyncio.wait_for(client.done, 10)
            assert bytes(client.received) == payload
            print(f"\n[{policy}] client wire max {relay.largest} "
                  f"first {sizes[:3]} last {sizes[-1:]} samples {len(sizes)}")
            grown = [s for s in sizes if s[1] > START]
            print(f"[{policy}] first grown sample {grown[:1]}")
            if policy == "required":
                assert relay.largest["client"] == PEER_DEFAULT, relay.largest
                assert grown and grown[0][2] < 2 * 1024 * 1024, grown[:1]
    finally:
        relay.transport.close()
        server.close()


async def test_paced_sender_under_basic_grows_in_a_gap():
    # A media-like sender: 10 KB every 10 ms from before the handshake.
    server, relay, port = await _server(_cfg(False))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True),
                           wait_connected=False) as client:
            quic = client._quic
            sid = quic.get_next_available_stream_id()
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            grown_at = None
            while loop.time() - t0 < 3 and grown_at is None:
                quic.send_stream_data(sid, b"m" * 10_000)
                q = quic.path_quality()
                if q and q["send_mtu"] > START:
                    grown_at = (loop.time() - t0, q["bytes_sent"])
                await asyncio.sleep(0.01)
            print(f"\n[paced basic] grown at {grown_at}")
            assert grown_at is not None
    finally:
        relay.transport.close()
        server.close()


async def test_mtu_max_caps_discovery_and_advertised_size():
    cap = 1350
    server, relay, port = await _server(_cfg(False, "required"))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", mtu_max=cap)) as client:
            quic = client._quic
            assert quic.local_transport_parameters["max_udp_payload_size"] == cap
            await _reach(quic, send_mtu=cap - IPV4_OVERHEAD, mtu_probe_sent=False)
            # The peer probes up to the advertised payload size: the cap itself.
            await _eventually(lambda: Echo.last is not None)
            await _reach(Echo.last._quic, send_mtu=cap, mtu_probe_sent=False)
        assert relay.largest == {"client": cap - IPV4_OVERHEAD, "server": cap}
    finally:
        relay.transport.close()
        server.close()


async def test_mtu_max_both_ends_reaches_above_default():
    server, relay, port = await _server(_cfg(False, "required", mtu_max=1500))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", mtu_max=1500)) as client:
            await _reach(client._quic, send_mtu=1500 - IPV4_OVERHEAD)
    finally:
        relay.transport.close()
        server.close()


# -- a path with a small MTU -----------------------------------------------

@pytest.mark.parametrize("path_mtu,expect,lost_probes",
                         [(1300, START, [PEER_DEFAULT, 1400]),
                          (1450, 1400, [PEER_DEFAULT])])
async def test_small_path_settles_and_data_flows(path_mtu, expect, lost_probes):
    # picoquic tries the peer's size (1440), then 1400, then stops: a path
    # under 1428 IP bytes keeps the start size. A lost probe counts as a
    # lost packet and the congestion controller is told.
    server, relay, port = await _server(_cfg(False, "required"), path_mtu)
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "required"),
                           create_protocol=Client) as client:
            quic = client._quic
            before = quic.path_quality()
            q, settle = await _reach(quic, send_mtu=expect,
                                     send_mtu_max_tried=lost_probes[-1],
                                     mtu_probe_sent=False)
            assert q["lost"] - before["lost"] == len(lost_probes), (before, q)
            payload = os.urandom(1024 * 1024)
            await _send_all(quic, quic.get_next_available_stream_id(), payload)
            await asyncio.wait_for(client.done, 15)
            assert bytes(client.received) == payload
            after = await _fresh(quic)
            print(f"\n[path {path_mtu}] send_mtu {q['send_mtu']} tried "
                  f"{q['send_mtu_max_tried']} settle {settle * 1000:.0f} ms "
                  f"dropped {relay.dropped} lost {before['lost']}->{q['lost']}"
                  f"->{after['lost']} timer {q['timer_losses']} "
                  f"cwin {before['cwin']}->{q['cwin']}->{after['cwin']}")
        assert relay.dropped["client"] == lost_probes, relay.dropped
        assert relay.largest["client"] == expect, relay.largest
    finally:
        relay.transport.close()
        server.close()


# -- WebTransport ----------------------------------------------------------

def _wt_cfg(is_client, pmtud):
    cfg = QuicConfiguration(is_client=is_client, pmtud=pmtud,
                            congestion_control_algorithm="newreno")
    if is_client:
        cfg.cafile = CA_FILE
    return cfg


@pytest.mark.parametrize("policy,expect", [("blocked", START),
                                           ("required", PEER_DEFAULT)])
async def test_webtransport_reports_send_mtu(policy, expect):
    port = next_port()
    sessions = []

    async def handler(session):
        sessions.append(session)
        await session._session_closed.wait()

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_wt_cfg(False, policy))
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE,
                                        configuration=_wt_cfg(True, policy)) as wt:
            assert wt.path_quality()["send_mtu"] == START
            await _eventually(lambda: bool(sessions))
            if expect == START:
                sid = await wt.create_stream(bidir=False)
                wt.send_stream_data(sid, b"w" * 256 * 1024, end_stream=True)
                await _eventually(
                    lambda: wt.path_quality()["bytes_sent"] > 256 * 1024)
                q = await _fresh(wt)
                assert (q["send_mtu"], q["send_mtu_max_tried"],
                        q["mtu_probe_sent"]) == (START, 0, False), q
            await _reach(wt, send_mtu=expect)
            await _reach(sessions[0], send_mtu=expect)
    finally:
        server.close()
