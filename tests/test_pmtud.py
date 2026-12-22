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
from aiopquic.asyncio.client import QuicClientEngine
from aiopquic.quic.events import PathMtuChanged, StreamDataReceived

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


def _cfg(is_client, pmtud="basic", mtu_max=None, cc="newreno", refresh=None):
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN],
                            pmtud=pmtud, mtu_max=mtu_max,
                            congestion_control_algorithm=cc,
                            path_refresh_interval=refresh)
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
        self.mtu_events = []

    def quic_event_received(self, event):
        if isinstance(event, PathMtuChanged):
            self.mtu_events.append(event)
        elif isinstance(event, StreamDataReceived):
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
        self.mtu_events = []

    def quic_event_received(self, event):
        if isinstance(event, PathMtuChanged):
            self.mtu_events.append(event)
        elif isinstance(event, StreamDataReceived):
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


# -- size changes: count, time and PathMtuChanged ----------------------------
# Without path_refresh_interval a change is counted at the next snapshot a
# read asks for, and no event is sent. With it, the sweep sees each change
# within one interval and sends one event, whether or not anyone reads.

REFRESH = 0.2


def _changes(events):
    return [(e.previous_send_mtu, e.send_mtu, e.changes, e.path_id) for e in events]


def _assert_chain(events, q, sizes):
    """One event per change, in order, each from the size before it: the
    first grows from the start size; the count and size match a later read.
    Losses through the test relay can send picoquic back to the start size
    and grow again, so a run may hold more than one change."""
    assert events, q
    assert events[0].previous_send_mtu == START, _changes(events)
    for i, e in enumerate(events):
        assert e.changes == i + 1 and e.path_id == 0, _changes(events)
        assert e.previous_send_mtu != e.send_mtu, _changes(events)
        assert {e.previous_send_mtu, e.send_mtu} <= sizes, _changes(events)
        if i:
            assert e.previous_send_mtu == events[i - 1].send_mtu, _changes(events)
    assert q["send_mtu_changes"] == len(events), (q, _changes(events))
    assert q["send_mtu"] == events[-1].send_mtu, (q, _changes(events))


async def _transfer(client, size=1024 * 1024):
    quic = client._quic
    payload = os.urandom(size)
    await _send_all(quic, quic.get_next_available_stream_id(), payload)
    await asyncio.wait_for(client.done, 15)
    assert bytes(client.received) == payload


async def _settled(*conns):
    """Wait out one sweep so every change so far has its event."""
    await asyncio.sleep(REFRESH * 1.5)
    return [conn.path_quality(fresh=True) for conn in conns]


def _assert_unchanged_or_first(q):
    if q["send_mtu_changes"] == 0:
        assert (q["send_mtu"], q["send_mtu_changed_us"]) == (START, 0), q
    else:
        assert q["send_mtu_changes"] == 1 and q["send_mtu"] != START, q
        assert 0 < q["send_mtu_changed_us"] <= q["time_us"], q


@pytest.mark.parametrize("refresh", [None, REFRESH])
@pytest.mark.parametrize("policy", ["basic", "required", "blocked"])
async def test_change_count_starts_at_zero(policy, refresh):
    server, relay, port = await _server(_cfg(False, policy, refresh=refresh))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, policy, refresh=refresh)) as client:
            q = client._quic.path_quality()
            if policy != "blocked":
                # A snapshot can see the first probe acked before this read.
                _assert_unchanged_or_first(q)
            else:
                assert (q["send_mtu_changes"], q["send_mtu_changed_us"]) == (0, 0), q
    finally:
        relay.transport.close()
        server.close()


async def test_off_counts_at_reads_without_events():
    # The client sends; the server echoes: neither gets an event, and the
    # change shows in the count at a read.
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
                await _fresh(quic)
            assert quic.path_quality()["send_mtu_changed_us"] == q["send_mtu_changed_us"]
            sq, _ = await _reach(Echo.last._quic, send_mtu=PEER_DEFAULT)
            assert sq["send_mtu_changes"] == 1, sq
            assert client.mtu_events == [] and Echo.last.mtu_events == []
    finally:
        relay.transport.close()
        server.close()


async def test_sender_is_told_once_without_polling():
    # No path_quality call until the transfer is done: the sweep sees the
    # change on both ends.
    server, relay, port = await _server(_cfg(False, "required", refresh=REFRESH))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", refresh=REFRESH),
                           create_protocol=Client, wait_connected=False) as client:
            await _transfer(client)
            await _eventually(lambda: client.mtu_events and Echo.last.mtu_events)
            assert client.mtu_events[:1] == [PathMtuChanged(PEER_DEFAULT, START, 0, 1)]
            assert Echo.last.mtu_events[:1] == [PathMtuChanged(PEER_DEFAULT, START, 0, 1)]
            q, sq = await _settled(client._quic, Echo.last._quic)
            _assert_chain(client.mtu_events, q, {START, PEER_DEFAULT})
            _assert_chain(Echo.last.mtu_events, sq, {START, PEER_DEFAULT})
            assert 0 < q["send_mtu_changed_us"] <= q["time_us"], q
            print(f"\n[sender] client {_changes(client.mtu_events)} "
                  f"server {_changes(Echo.last.mtu_events)}")
        assert relay.largest == {"client": PEER_DEFAULT, "server": PEER_DEFAULT}
    finally:
        relay.transport.close()
        server.close()


async def test_idle_connection_is_told_within_an_interval():
    # Nothing is sent after the handshake and nothing reads: "required"
    # grows each end, and each is told once, an interval after at most.
    server, relay, port = await _server(_cfg(False, "required", refresh=REFRESH))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", refresh=REFRESH),
                           create_protocol=Client) as client:
            await _eventually(lambda: client.mtu_events and Echo.last
                              and Echo.last.mtu_events)
            await asyncio.sleep(REFRESH * 3)
            assert _changes(client.mtu_events) == [(START, PEER_DEFAULT, 1, 0)]
            assert _changes(Echo.last.mtu_events) == [(START, PEER_DEFAULT, 1, 0)]
            q = client._quic.path_quality()
            assert (q["send_mtu"], q["send_mtu_changes"]) == (PEER_DEFAULT, 1), q
            # Seen at the first snapshot after the change.
            assert q["send_mtu_changed_us"] <= q["time_us"], q
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("refresh", [None, REFRESH])
async def test_blocked_reports_no_change(refresh):
    server, relay, port = await _server(_cfg(False, "blocked", refresh=refresh))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "blocked", refresh=refresh),
                           create_protocol=Client) as client:
            await _transfer(client)
            q = await _fresh(client._quic)
            assert (q["send_mtu"], q["send_mtu_changes"], q["send_mtu_changed_us"]) \
                == (START, 0, 0), q
            sq = await _fresh(Echo.last._quic)
            assert sq["send_mtu_changes"] == 0, sq
            if refresh:
                await _settled(client._quic)
            assert client.mtu_events == [] and Echo.last.mtu_events == []
    finally:
        relay.transport.close()
        server.close()


@pytest.mark.parametrize("path_mtu,expect,tried",
                         [(1300, [], 1400),
                          (1450, [(START, 1400, 1, 0)], PEER_DEFAULT)])
async def test_small_path_change_sequence(path_mtu, expect, tried):
    # Lost probes change no size: 1300 keeps the start size, 1450 settles
    # at 1400 in one change.
    server, relay, port = await _server(_cfg(False, "required", refresh=REFRESH),
                                        path_mtu)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", refresh=REFRESH),
                           create_protocol=Client) as client:
            quic = client._quic
            await _reach(quic, send_mtu=expect[-1][1] if expect else START,
                         mtu_probe_sent=False, send_mtu_max_tried=tried)
            await _transfer(client)
            (q,) = await _settled(quic)
            if expect:
                assert _changes(client.mtu_events)[:1] == expect
                _assert_chain(client.mtu_events, q, {START, expect[0][1]})
            else:
                assert client.mtu_events == [] and q["send_mtu_changes"] == 0, q
    finally:
        relay.transport.close()
        server.close()


async def test_path_shrinks_mid_connection():
    # The path drops to 1300 after discovery: full-size losses send picoquic
    # back to the start size, and its new probes are lost.
    server, relay, port = await _server(_cfg(False, "required", refresh=REFRESH))
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, "required", refresh=REFRESH),
                           create_protocol=Client) as client:
            quic = client._quic
            await _reach(quic, send_mtu=PEER_DEFAULT)
            relay.path_mtu = 1300
            await _transfer(client, 4 * 1024 * 1024)
            await _reach(quic, send_mtu=START)
            (q,) = await _settled(quic)
            print(f"\n[shrink] {_changes(client.mtu_events)} {q['send_mtu']} "
                  f"tried {q['send_mtu_max_tried']} lost {q['lost']}")
            assert _changes(client.mtu_events) == [(START, PEER_DEFAULT, 1, 0),
                                                   (PEER_DEFAULT, START, 2, 0)]
            assert (q["send_mtu"], q["send_mtu_changes"]) == (START, 2), q
    finally:
        relay.transport.close()
        server.close()


async def test_two_connections_keep_their_own_counts():
    # One client engine, one server: one connection through a 1300 path
    # (no change), one direct (one change), on both ends.
    server_port = next_port()
    Echo.all = []
    server = await serve("127.0.0.1", server_port,
                         configuration=_cfg(False, "required", refresh=REFRESH),
                         create_protocol=Echo)
    loop = asyncio.get_running_loop()
    relays = []
    for path_mtu in (1300, None):
        port = next_port()
        _, r = await loop.create_datagram_endpoint(
            lambda m=path_mtu: Relay(server_port, m), local_addr=("127.0.0.1", port))
        relays.append((port, r))
    engine = QuicClientEngine()
    ccfg = _cfg(True, "required", refresh=REFRESH)
    try:
        async with connect("127.0.0.1", relays[0][0], configuration=ccfg,
                           create_protocol=Client, engine=engine) as small, \
                connect("127.0.0.1", relays[1][0], configuration=ccfg,
                        create_protocol=Client, engine=engine) as direct:
            await _reach(direct._quic, send_mtu=PEER_DEFAULT)
            await _reach(small._quic, send_mtu_max_tried=1400, mtu_probe_sent=False)
            await _transfer(small)
            await _transfer(direct)
            qs, qd = await _settled(small._quic, direct._quic)
            assert (qs["send_mtu"], qs["send_mtu_changes"]) == (START, 0), qs
            assert small.mtu_events == []
            _assert_chain(direct.mtu_events, qd, {START, PEER_DEFAULT})
            assert len(Echo.all) == 2
            ends = {}
            for e in Echo.all:
                ends[e.mtu_events == []] = (e, e._quic.path_quality())
            assert set(ends) == {True, False}, [_changes(e.mtu_events) for e in Echo.all]
            assert ends[True][1]["send_mtu_changes"] == 0, ends[True][1]
            _assert_chain(ends[False][0].mtu_events, ends[False][1], {START, PEER_DEFAULT})
    finally:
        engine.close()
        for _, r in relays:
            r.transport.close()
        server.close()


async def _next_mtu_event(session, timeout=5.0):
    events = session.events()
    try:
        async with asyncio.timeout(timeout):
            async for ev in events:
                if isinstance(ev, PathMtuChanged):
                    return ev
    finally:
        await events.aclose()


def _queued_mtu_events(session):
    return [e for e in session._event_queue._queue if isinstance(e, PathMtuChanged)]


def _wt_refresh_cfg(is_client, policy, refresh):
    cfg = _wt_cfg(is_client, policy)
    cfg.path_refresh_interval = refresh
    return cfg


@pytest.mark.parametrize("refresh", [None, REFRESH])
@pytest.mark.parametrize("policy", ["blocked", "required"])
async def test_webtransport_change_count_and_event(policy, refresh):
    # Neither end sends after the handshake. With the option each session
    # is told once; without it neither is, and reads count the change.
    port = next_port()
    sessions = []

    async def handler(session):
        sessions.append(session)
        await session._session_closed.wait()

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=_wt_refresh_cfg(False, policy, refresh))
    try:
        async with connect_webtransport(
                "127.0.0.1", port, "/wt", sni=SNI, ca_file=CA_FILE,
                configuration=_wt_refresh_cfg(True, policy, refresh)) as wt:
            q = wt.path_quality()
            if policy == "required":
                _assert_unchanged_or_first(q)
            else:
                assert (q["send_mtu_changes"], q["send_mtu_changed_us"]) == (0, 0), q
            await _eventually(lambda: bool(sessions))
            if policy == "required" and refresh:
                ev = await _next_mtu_event(sessions[0])
                assert ev == PathMtuChanged(PEER_DEFAULT, START, 0, 1)
                ev = await _next_mtu_event(wt)
                assert ev == PathMtuChanged(PEER_DEFAULT, START, 0, 1)
                q = wt.path_quality()
                assert (q["send_mtu"], q["send_mtu_changes"]) == (PEER_DEFAULT, 1), q
                assert q["send_mtu_changed_us"] > 0, q
                sq = sessions[0].path_quality()
                assert (sq["send_mtu"], sq["send_mtu_changes"]) == (PEER_DEFAULT, 1), sq
                await asyncio.sleep(REFRESH * 2)
                assert _queued_mtu_events(wt) == _queued_mtu_events(sessions[0]) == []
            elif policy == "required":
                q, _ = await _reach(wt, send_mtu=PEER_DEFAULT, send_mtu_changes=1)
                assert q["send_mtu_changed_us"] > 0, q
                sq, _ = await _reach(sessions[0], send_mtu=PEER_DEFAULT,
                                     send_mtu_changes=1)
                assert _queued_mtu_events(wt) == _queued_mtu_events(sessions[0]) == []
            else:
                sq, q = await _fresh(sessions[0]), await _fresh(wt)
                assert (sq["send_mtu"], sq["send_mtu_changes"]) == (START, 0), sq
                assert (q["send_mtu"], q["send_mtu_changes"]) == (START, 0), q
                if refresh:
                    await asyncio.sleep(REFRESH * 2)
                assert _queued_mtu_events(wt) == _queued_mtu_events(sessions[0]) == []
    finally:
        server.close()
