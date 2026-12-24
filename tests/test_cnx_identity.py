"""A connection's cnx_ptr names that connection only, also once picoquic
has freed it and a later connection got its address: what was queued for
the old one is dropped, never applied to the new one."""
import asyncio
import os
import random
import ssl
import time

import pytest

try:
    from .test_loopback import (
        ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI, SPSC_EVT_ALMOST_READY,
        SPSC_EVT_APP_CLOSE, SPSC_EVT_CLOSE, SPSC_EVT_READY, SPSC_EVT_STREAM_DATA,
        SPSC_EVT_TX_CLOSE, start_server, wait_for_ready,
    )
    from ._ports import next_port
except ImportError:
    from test_loopback import (
        ALPN, CA_FILE, CERT_FILE, KEY_FILE, SNI, SPSC_EVT_ALMOST_READY,
        SPSC_EVT_APP_CLOSE, SPSC_EVT_CLOSE, SPSC_EVT_READY, SPSC_EVT_STREAM_DATA,
        SPSC_EVT_TX_CLOSE, start_server, wait_for_ready,
    )
    from _ports import next_port

from aiopquic._binding._transport import (
    FANOUT_QUIC_STREAM, FANOUT_WT_STREAM, DestSet, TransportContext,
    _cnx_address, stream_ctx_create, stream_ctx_destroy,
)
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.webtransport import (
    WebTransportClient, WebTransportError, connect_webtransport, serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")

RING = 1 << 16
CNXS = 8
ROUNDS = 20
SID = 3     # the server's first unidirectional stream


def _wait(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not cond():
        time.sleep(0.005)
    return cond()


class _Pair:
    """A server and a client transport, with what each has received."""

    def __init__(self, server, client, port):
        self.server, self.client, self.port = server, client, port
        self.seen = []              # client events
        self.closed = set()         # server cnxs that reported a close
        self.dialed = set()         # server cnxs dial() returned

    def drain(self):
        ready = []
        for e in self.server.drain_rx():
            if e[0] in (SPSC_EVT_ALMOST_READY, SPSC_EVT_READY) and e[5]:
                ready.append(e[5])
            elif e[0] in (SPSC_EVT_CLOSE, SPSC_EVT_APP_CLOSE):
                self.closed.add(e[5])
        self.seen += [(e[0], e[1], bytes(e[2]) if e[2] is not None else b"", e[5])
                      for e in self.client.drain_rx()]
        return ready

    def dial(self):
        """Open a connection; returns (server's cnx, client's cnx)."""
        n = len(self.seen)
        self.client.create_client_connection(
            "127.0.0.1", self.port, sni=SNI, alpn=ALPN)
        got = []

        def ready():
            got.extend(c for c in self.drain() if c not in self.dialed)
            return got and any(e[0] == SPSC_EVT_READY and e[3] for e in self.seen[n:])
        assert _wait(ready), "no connection"
        self.dialed.add(got[0])
        return got[0], next(e[3] for e in self.seen[n:]
                            if e[0] == SPSC_EVT_READY and e[3])

    def close(self, cnx):
        """Close cnx and wait until picoquic has deleted it."""
        self.server.push_tx_event(SPSC_EVT_TX_CLOSE, 0, cnx_ptr=cnx)
        self.server.wake_up()

        def gone():
            self.drain()
            return _cnx_address(cnx) == 0
        assert _wait(gone, 15.0), "connection not deleted"

    def dropped(self):
        return self.server.counters["tx_event_dropped_dead_cnx"]

    def data(self, cnx, sid):
        return b"".join(e[2] for e in self.seen
                        if e[0] == SPSC_EVT_STREAM_DATA and e[1:4:2] == (sid, cnx))


@pytest.fixture
def pair():
    port = next_port()
    server = start_server(port)
    client = TransportContext()
    client.start(port=0, alpn=ALPN, is_client=True, ca_file=CA_FILE)
    assert wait_for_ready(client)
    try:
        yield _Pair(server, client, port)
    finally:
        client.stop()
        server.stop()


@pytest.fixture
def reused(pair):
    """(pair, old cnx, new cnx, the client's cnx of new): picoquic gave new
    the address old had."""
    freed = {}
    for _ in range(ROUNDS):
        opened = [pair.dial() for _ in range(CNXS)]
        for new, peer in opened:
            old = freed.get(_cnx_address(new))
            if old is not None:
                return pair, old, new, peer
        freed.update((_cnx_address(new), new) for new, _ in opened)
        for new, _ in opened:
            pair.close(new)
    if "libasan" in os.environ.get("LD_PRELOAD", ""):
        pytest.skip("AddressSanitizer quarantines freed memory")
    pytest.fail("no address was reused")


@pytest.fixture
def sc():
    sc = stream_ctx_create()
    yield sc
    stream_ctx_destroy(sc)


def _own_stream_works(pair, new, peer):
    """new still sends its own first stream, and nothing but its own bytes."""
    pair.server.tx_send_stream(new, SID, b"own")

    def arrived():
        pair.drain()
        return len(pair.data(peer, SID)) >= 3
    assert _wait(arrived), "the new connection's stream did not arrive"
    assert pair.data(peer, SID) == b"own"


def test_handles_differ_at_one_address(reused):
    pair, old, new, _ = reused
    assert old != new
    assert _cnx_address(old) == 0
    assert pair.server.peer_address(new) is not None


@pytest.mark.parametrize("kind", [FANOUT_QUIC_STREAM, FANOUT_WT_STREAM])
def test_fanout_to_a_freed_cnx_misses_the_new_one(reused, sc, kind):
    pair, old, new, peer = reused
    dests = DestSet(pair.server)
    dests._add((pair.server, kind, old, SID, sc, RING, None))
    before = pair.dropped()
    assert pair.server.fanout(dests, b"stale") is None
    assert _wait(lambda: pair.dropped() == before + 1), "mark not dropped"
    _own_stream_works(pair, new, peer)


def test_write_to_a_freed_cnx_misses_the_new_one(reused, sc):
    pair, old, new, peer = reused
    before = pair.dropped()
    assert pair.server.tx_send_atomic(SID, b"stale", False, old, sc, RING) == 0
    assert _wait(lambda: pair.dropped() == before + 1), "mark not dropped"
    _own_stream_works(pair, new, peer)


def test_close_of_a_freed_cnx_leaves_the_new_one_open(reused):
    pair, old, new, peer = reused
    before = pair.dropped()
    pair.server.push_tx_event(SPSC_EVT_TX_CLOSE, 0, cnx_ptr=old)
    pair.server.wake_up()
    assert _wait(lambda: pair.dropped() == before + 1), "close not dropped"
    _own_stream_works(pair, new, peer)
    assert new not in pair.closed


def test_handles_hold_while_others_close(pair):
    """More connections than the cnx index first holds, half closed in
    random order: each one left still has its handle, and closed ones
    free their slots."""
    opened = [pair.dial() for _ in range(100)]
    assert pair.server.counters["live_cnxs"] == 100
    gone = random.Random(2474).sample(opened, 50)
    for cnx, _ in gone:
        pair.close(cnx)
    left = {cnx: peer for cnx, peer in opened if (cnx, peer) not in gone}
    assert pair.server.counters["live_cnxs"] == 50
    for peer in left.values():
        pair.client.tx_send_stream(peer, 2, b"hi")     # client's first uni stream
    got = {}

    def arrived():
        for e in pair.server.drain_rx():
            if e[0] == SPSC_EVT_STREAM_DATA:
                got[e[5]] = got.get(e[5], b"") + bytes(e[2])
        return len(got) >= len(left)
    assert _wait(arrived), f"{len(got)} of {len(left)} connections sent"
    assert set(got) == set(left)
    assert all(data == b"hi" for data in got.values())
    assert pair.server.counters["live_cnxs"] == 50


def test_last_events_of_a_cnx_carry_its_handle(pair):
    """picoquic reports a close while it deletes the connection."""
    cnx, _ = pair.dial()
    pair.client.stop()
    pair.server.stop()
    pair.closed.update(e[5] for e in pair.server.drain_rx()
                       if e[0] in (SPSC_EVT_CLOSE, SPSC_EVT_APP_CLOSE))
    assert cnx in pair.closed


@pytest.fixture
async def wt():
    """(server transport, client transport, its accepted sessions, open)."""
    port = next_port()
    accepted = []
    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=accepted.append,
        cert_file=CERT_FILE, key_file=KEY_FILE)
    client = TransportContext()
    client.start(is_client=True, alpn="h3", ca_file=CA_FILE,
                 max_datagram_frame_size=64 * 1024)

    async def dial():
        n = len(accepted)
        session = WebTransportClient(client, "127.0.0.1", port, "/wt", sni=SNI)
        await session.open(timeout=5.0)
        assert await _until(lambda: len(accepted) > n), "no server session"
        return session
    try:
        yield server._transport, client, accepted, dial
    finally:
        client.stop()
        server.close()


async def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not cond():
        await asyncio.sleep(0.005)
    return cond()


@pytest.mark.asyncio
async def test_wt_server_cnx_goes_when_its_peer_closes(wt):
    """h3zero takes the cnx's callback back at the peer's close; the cnx still
    leaves the table, once, when picoquic deletes it."""
    server, _, accepted, dial = wt
    seen = set()
    for _ in range(3):
        accepted.clear()
        sessions = [await dial() for _ in range(CNXS)]
        cnxs = [s._state.cnx_ptr for s in accepted]
        assert server.counters["live_cnxs"] == CNXS
        assert len({_cnx_address(c) for c in cnxs} - {0}) == CNXS
        assert seen.isdisjoint(cnxs)
        seen.update(cnxs)
        for s in sessions:
            await s.aclose()
            await s.detach()
        assert await _until(lambda: server.counters["live_cnxs"] == 0), (
            f"{server.counters['live_cnxs']} cnxs left")
        assert not any(_cnx_address(c) for c in cnxs)


@pytest.mark.asyncio
async def test_wt_client_cnx_outlives_its_released_session(wt):
    """A closed client cnx stays with picoquic until the transport stops, and
    in the table as long."""
    _, client, _, dial = wt
    session = await dial()
    cnx = session._state.cnx_ptr
    await session.aclose()
    await session.detach()
    del session
    pops = client.counters["tx_event_ring_pushes"]
    assert await _until(lambda: client.counters["tx_event_ring_pops"] >= pops)
    assert client.counters["live_cnxs"] == 1
    assert _cnx_address(cnx) != 0
    client.stop()
    assert client.counters["live_cnxs"] == 0
    assert _cnx_address(cnx) == 0


@pytest.mark.asyncio
async def test_dual_server_forgets_a_deleted_cnx():
    """Neither the router nor the snapshot cache keeps a deleted cnx: raw QUIC,
    a WebTransport session, and an h3 connection that never had one."""
    port = next_port()
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)

    async def accept(session):
        pass
    server = await serve_dispatch("127.0.0.1", port, configuration=cfg,
                                  wt_path="/wt", wt_handler=accept)
    transport, router = server.transports[0], server._router
    client = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                               verify_mode=ssl.CERT_NONE)
    seen = {}

    async def note(is_h3):
        assert await _until(lambda: is_h3 in router._is_h3.values())
        seen.update(router._is_h3)
        assert all(transport.peer_address(c) for c in router._is_h3)

    async def gone():
        assert await _until(lambda: not router._is_h3), router._is_h3
    try:
        for _ in range(3):
            async with connect("127.0.0.1", port, configuration=client):
                await note(False)
            await gone()
            async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                            verify_peer=False):
                await note(True)
            await gone()
            with pytest.raises(WebTransportError):
                async with connect_webtransport("127.0.0.1", port, "/no", sni=SNI,
                                                verify_peer=False):
                    pass
            await gone()
        assert len(seen) >= 6
        assert transport.counters["live_cnxs"] == 0
        assert not any(transport.peer_address(c) for c in seen)
    finally:
        server.close()
