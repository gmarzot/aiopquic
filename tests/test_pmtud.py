"""Packet size: path_quality() reports it and counts its changes; pmtud steers
discovery.

Paths start at 1252 bytes of UDP payload on IPv4 and grow only when an MTU
probe is acked. A UDP relay in the test process stands in for a path with a
small MTU: it drops datagrams too large for it, as a router would, and
records the sizes it forwards, which is what went on the wire.
"""
import asyncio
import os
import ssl

import pytest

from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.asyncio.client import QuicClientEngine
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
START_IPV6 = 1232
PEER_DEFAULT = 1440  # picoquic's default max_udp_payload_size

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


def _cfg(is_client, pmtud="basic", cc="newreno"):
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN],
                            pmtud=pmtud, congestion_control_algorithm=cc)
    if is_client:
        cfg.verify_mode = ssl.CERT_NONE
    else:
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


class Echo(QuicConnectionProtocol):
    """Echoes each stream back; keeps the last instance for its path_quality."""

    last = None
    all = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Echo.last = self
        Echo.all.append(self)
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
    Echo.all = []
    server = await serve("127.0.0.1", server_port, configuration=scfg,
                         create_protocol=Echo)
    _, relay = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: Relay(server_port, path_mtu), local_addr=("127.0.0.1", relay_port))
    return server, relay, relay_port


# -- configuration ---------------------------------------------------------

def test_defaults_unchanged():
    cfg = QuicConfiguration()
    assert cfg.pmtud == "basic"


@pytest.mark.parametrize("policy", ["basic", "required", "delayed", "blocked"])
def test_pmtud_policies_accepted(policy):
    assert QuicConfiguration(pmtud=policy).pmtud == policy


@pytest.mark.parametrize("policy", ["Required", "probe", "", None])
def test_pmtud_unknown_rejected(policy):
    with pytest.raises(ValueError):
        QuicConfiguration(pmtud=policy)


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
        # A timer loss during the transfer (slow hosts) resets the size and
        # repeats the same probes.
        dropped = relay.dropped["client"]
        assert dropped and dropped == lost_probes * (len(dropped) // len(lost_probes)), \
            relay.dropped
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
            # Under "required" the first probe may be acked by now.
            assert wt.path_quality()["send_mtu"] in (START, expect)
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


# -- size changes ------------------------------------------------------------
# Counted when a snapshot arrives, against the previous one (the start size
# before the first); path_quality() asks for one at each call.


async def _transfer(client, size=1024 * 1024):
    quic = client._quic
    payload = os.urandom(size)
    await _send_all(quic, quic.get_next_available_stream_id(), payload)
    await asyncio.wait_for(client.done, 15)
    assert bytes(client.received) == payload


def _assert_unchanged_or_first(q):
    if q["send_mtu_changes"] == 0:
        assert (q["send_mtu"], q["send_mtu_changed_us"]) == (START, 0), q
    else:
        assert q["send_mtu_changes"] == 1 and q["send_mtu"] != START, q
        assert 0 < q["send_mtu_changed_us"] <= q["time_us"], q


@pytest.mark.parametrize("policy", ["basic", "required", "blocked"])
async def test_change_count_starts_at_zero(policy):
    server, relay, port = await _server(_cfg(False, policy))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, policy)) as client:
            q = client._quic.path_quality()
            if policy != "blocked":
                # A snapshot can see the first probe acked before this read.
                _assert_unchanged_or_first(q)
            else:
                assert (q["send_mtu_changes"], q["send_mtu_changed_us"]) == (0, 0), q
    finally:
        relay.transport.close()
        server.close()


async def test_change_counted_once_with_its_time():
    server, relay, port = await _server(_cfg(False, "required"))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "required"),
                           create_protocol=Client) as client:
            quic = client._quic
            await _transfer(client)
            q, _ = await _reach(quic, send_mtu=PEER_DEFAULT)
            assert q["send_mtu_changes"] == 1, q
            assert 0 < q["send_mtu_changed_us"] <= q["time_us"], q
            for _ in range(3):
                later = await _fresh(quic)
            assert (later["send_mtu_changes"], later["send_mtu_changed_us"]) \
                == (1, q["send_mtu_changed_us"]), later
            sq, _ = await _reach(Echo.last._quic, send_mtu=PEER_DEFAULT)
            assert sq["send_mtu_changes"] == 1, sq
    finally:
        relay.transport.close()
        server.close()


async def test_blocked_reports_no_change():
    server, relay, port = await _server(_cfg(False, "blocked"))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "blocked"),
                           create_protocol=Client) as client:
            await _transfer(client)
            q = await _fresh(client._quic)
            assert (q["send_mtu"], q["send_mtu_changes"], q["send_mtu_changed_us"]) \
                == (START, 0, 0), q
            sq = await _fresh(Echo.last._quic)
            assert sq["send_mtu_changes"] == 0, sq
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("path_mtu,expect,tried",
                         [(1300, START, 1400), (1450, 1400, PEER_DEFAULT)])
async def test_small_path_change_count(path_mtu, expect, tried):
    # Lost probes change no size: 1300 keeps the start size, 1450 settles
    # at 1400 in one change.
    server, relay, port = await _server(_cfg(False, "required"), path_mtu)
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "required"),
                           create_protocol=Client) as client:
            quic = client._quic
            q, _ = await _reach(quic, send_mtu=expect, mtu_probe_sent=False,
                                send_mtu_max_tried=tried)
            assert q["send_mtu_changes"] == (expect != START), q
    finally:
        relay.transport.close()
        server.close()


async def test_path_shrinks_mid_connection():
    # The path drops to 1300 after discovery: full-size losses send picoquic
    # back to the start size, and its new probes are lost.
    server, relay, port = await _server(_cfg(False, "required"))
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True, "required"),
                           create_protocol=Client) as client:
            quic = client._quic
            q, _ = await _reach(quic, send_mtu=PEER_DEFAULT)
            assert q["send_mtu_changes"] == 1, q
            relay.path_mtu = 1300
            await _transfer(client, 4 * 1024 * 1024)
            q, _ = await _reach(quic, send_mtu=START)
            print(f"\n[shrink] {q['send_mtu']} changes {q['send_mtu_changes']} "
                  f"tried {q['send_mtu_max_tried']} lost {q['lost']}")
            assert q["send_mtu_changes"] == 2, q
            assert q["send_mtu_changed_us"] <= q["time_us"], q
    finally:
        relay.transport.close()
        server.close()


async def test_two_connections_keep_their_own_counts():
    # One client engine, one server: one connection through a 1300 path
    # (no change), one direct (one change), on both ends.
    server_port = next_port()
    Echo.all = []
    server = await serve("127.0.0.1", server_port,
                         configuration=_cfg(False, "required"), create_protocol=Echo)
    loop = asyncio.get_running_loop()
    relays = []
    for path_mtu in (1300, None):
        port = next_port()
        _, r = await loop.create_datagram_endpoint(
            lambda m=path_mtu: Relay(server_port, m), local_addr=("127.0.0.1", port))
        relays.append((port, r))
    engine = QuicClientEngine()
    ccfg = _cfg(True, "required")
    try:
        async with connect("127.0.0.1", relays[0][0], configuration=ccfg,
                           create_protocol=Client, engine=engine) as small, \
                connect("127.0.0.1", relays[1][0], configuration=ccfg,
                        create_protocol=Client, engine=engine) as direct:
            qd, _ = await _reach(direct._quic, send_mtu=PEER_DEFAULT)
            qs, _ = await _reach(small._quic, send_mtu_max_tried=1400,
                                 mtu_probe_sent=False)
            assert (qs["send_mtu"], qs["send_mtu_changes"]) == (START, 0), qs
            assert qd["send_mtu_changes"] == 1, qd

            def ends():
                return sorted((q["send_mtu"], q["send_mtu_changes"], q["send_mtu_max_tried"])
                              for q in (e._quic.path_quality() for e in Echo.all))
            await _eventually(lambda: len(Echo.all) == 2
                              and ends() == [(START, 0, 1400), (PEER_DEFAULT, 1, 0)])
    finally:
        engine.close()
        for _, r in relays:
            r.transport.close()
        server.close()


@pytest.mark.parametrize("policy", ["blocked", "required"])
async def test_webtransport_change_count(policy):
    port = next_port()
    sessions = []

    async def handler(session):
        sessions.append(session)
        await session._session_closed.wait()

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_wt_cfg(False, policy))
    try:
        async with connect_webtransport(
                "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                configuration=_wt_cfg(True, policy)) as wt:
            q = wt.path_quality()
            if policy == "required":
                _assert_unchanged_or_first(q)
            else:
                assert (q["send_mtu_changes"], q["send_mtu_changed_us"]) == (0, 0), q
            await _eventually(lambda: bool(sessions))
            if policy == "required":
                q, _ = await _reach(wt, send_mtu=PEER_DEFAULT, send_mtu_changes=1)
                assert q["send_mtu_changed_us"] > 0, q
                await _reach(sessions[0], send_mtu=PEER_DEFAULT, send_mtu_changes=1)
            else:
                sq, q = await _fresh(sessions[0]), await _fresh(wt)
                assert (sq["send_mtu"], sq["send_mtu_changes"]) == (START, 0), sq
                assert (q["send_mtu"], q["send_mtu_changes"]) == (START, 0), q
    finally:
        server.close()


def _has_ipv6_loopback():
    import socket
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _has_ipv6_loopback(), reason="no IPv6 loopback")
@pytest.mark.parametrize("policy,expect", [("blocked", (START_IPV6, 0)),
                                           ("required", (PEER_DEFAULT, 1))])
async def test_ipv6_counts_from_its_start_size(policy, expect):
    port = next_port()
    server = await serve("::1", port, configuration=_cfg(False, policy),
                         create_protocol=Echo)
    try:
        async with connect("::1", port, configuration=_cfg(True, policy),
                           create_protocol=Client) as client:
            quic = client._quic
            assert quic.path_quality()["send_mtu"] == START_IPV6
            if policy == "blocked":
                await _transfer(client)
                q = await _fresh(quic)
            else:
                q, _ = await _reach(quic, send_mtu=expect[0])
            assert (q["send_mtu"], q["send_mtu_changes"]) == expect, q
    finally:
        server.close()
