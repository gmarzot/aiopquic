"""TransportContext.fanout_open(): one call opens a new uni stream on each
of several raw QUIC connections and WebTransport sessions of one transport
and writes the same bytes, priority and chain to each."""
import asyncio
import gc

import pytest

from aiopquic._binding._transport import (
    TransportContext, _fanout_fail_marks, _fanout_owed, _stream_ctx_refs,
    stream_ctx_create, stream_ctx_destroy,
)
from aiopquic.fanout import (
    DestSet, FANOUT_EVENT_RING_FULL, FANOUT_GONE, FANOUT_TOO_LARGE,
)

try:
    from .test_fanout import _payloads, _rig, _until
except ImportError:
    from test_fanout import _payloads, _rig, _until


class _Conn:
    """A raw QUIC connection as fanout_open() sees one, without a network."""

    def __init__(self, t, cap=4096, closed=False):
        self.transport = t
        self.cap = cap
        self.closed = closed
        self.next_sid = 3
        self.scs = {}

    def _fanout_dest(self, stream_id):
        return None

    def _fanout_open_dest(self, size):
        if self.closed:
            return FANOUT_GONE
        if size > self.cap:
            return FANOUT_TOO_LARGE
        sid, self.next_sid = self.next_sid, self.next_sid + 4
        sc = self.scs[sid] = stream_ctx_create()
        return (1, sid, sc, self.cap)

    def _fanout_open_undo(self, sid):
        stream_ctx_destroy(self.scs.pop(sid))
        self.next_sid = sid

    def release(self):
        for sc in self.scs.values():
            stream_ctx_destroy(sc)
        self.scs.clear()


def _alive():
    return TransportContext().counters["sc_alive_total"]


def test_one_event_opens_and_writes_every_stream():
    gc.collect()
    base = _alive()
    t = TransportContext()
    conns = [_Conn(t) for _ in range(3)]
    got = []
    ring0 = t.tx_event_ring_count
    pushes0 = t.counters["tx_event_ring_pushes"]
    assert t.fanout_open(conns, b"x" * 100, True, priority=7, chain=3,
                         order=9, on_created=lambda i, s: got.append((i, s))) is None
    assert t.tx_event_ring_count == ring0 + 1
    assert t.counters["tx_event_ring_pushes"] == pushes0 + 1
    assert sorted(got) == [(0, 3), (1, 3), (2, 3)]
    for c in conns:
        (sc,) = c.scs.values()
        assert t.tx_data_ring_used(sc) == 100
        assert _stream_ctx_refs(sc) == 2      # the conn's and the batch's
    assert (t.fanout_open_calls, t.fanout_open_writes,
            t.fanout_open_refusals) == (1, 3, 0)
    for c in conns:
        c.release()
    del conns, c
    gc.collect()
    assert _alive() == base + 3           # the queued batch's references
    del t
    gc.collect()
    assert _alive() == base


def test_refused_connection_gets_no_stream():
    t = TransportContext()
    ok, small, closed = _Conn(t), _Conn(t, cap=50), _Conn(t, closed=True)
    ring0 = t.tx_event_ring_count
    got = []
    assert t.fanout_open([ok, small, closed], b"y" * 100,
                         on_created=lambda i, s: got.append(i)) == [
        (1, FANOUT_TOO_LARGE), (2, FANOUT_GONE)]
    assert got == [0] and t.tx_event_ring_count == ring0 + 1
    assert list(ok.scs) == [3] and not small.scs and not closed.scs
    assert small.next_sid == closed.next_sid == 3
    assert t.fanout_open_refusals == 2
    # All refused: no event, no stream.
    assert t.fanout_open([small, closed], b"z" * 100) == [
        (0, FANOUT_TOO_LARGE), (1, FANOUT_GONE)]
    assert t.tx_event_ring_count == ring0 + 1
    ok.release()


def test_full_event_ring_refuses_every_connection():
    t = TransportContext(tx_ring_cap=8)
    filler = []
    while t.tx_event_ring_count < t.tx_event_ring_capacity:
        filler.append(_Conn(t))
        assert t.fanout_open([filler[-1]], b"f") is None
    conns = [_Conn(t) for _ in range(4)]
    assert t.fanout_open(conns, b"g" * 10) == [
        (i, FANOUT_EVENT_RING_FULL) for i in range(4)]
    assert all(not c.scs and c.next_sid == 3 for c in conns)
    for c in filler:
        c.release()


def test_start_rotates():
    t = TransportContext()
    conns = [_Conn(t) for _ in range(3)]
    firsts = []
    for _ in range(5):
        got = []
        assert t.fanout_open(conns, b"r",
                             on_created=lambda i, s: got.append(i)) is None
        assert sorted(got) == [0, 1, 2]
        firsts.append(got[0])
    assert firsts == [0, 1, 2, 0, 1]
    for c in conns:
        c.release()


def test_owed_batch_posts_on_next_call():
    t = TransportContext()
    conns = [_Conn(t) for _ in range(3)]
    ring0 = t.tx_event_ring_count
    _fanout_fail_marks(t, 1)
    assert t.fanout_open(conns, b"o" * 10, priority=1) is None
    assert _fanout_owed(t) == 3 and t.tx_event_ring_count == ring0
    assert t.fanout_open(conns, b"p" * 10) is None
    assert _fanout_owed(t) == 0 and t.tx_event_ring_count == ring0 + 2
    assert all(len(c.scs) == 2 for c in conns)
    for c in conns:
        c.release()


def test_bad_input_raises_and_counts_nothing():
    t1, t2 = TransportContext(), TransportContext()
    with pytest.raises(ValueError):
        t1.fanout_open([object()], b"x")
    with pytest.raises(ValueError):
        t1.fanout_open([_Conn(t2)], b"x")
    with pytest.raises(ValueError):
        t1.fanout_open([_Conn(t1)], b"x", order=1)
    with pytest.raises(OverflowError):
        t1.fanout_open([_Conn(t1)], b"x", priority=256)
    assert t1.fanout_open_calls == 0 and t1.tx_event_ring_count == 0
    assert t1.fanout_open([], b"x") is None
    assert t1.fanout_open_calls == 1


async def _opened(t, peers, data, end_stream, **kw):
    """fanout_open() to every peer; the stream id of each, in peer order."""
    ids = {}
    assert t.fanout_open([p.srv for p in peers], data, end_stream,
                         on_created=lambda i, s: ids.__setitem__(i, s),
                         **kw) is None
    assert await _until(lambda: len(ids) == len(peers)), ids
    assert all(ids.values()), ids
    return [ids[i] for i in range(len(peers))]


@pytest.mark.asyncio
async def test_open_reaches_quic_and_webtransport_peers():
    async with _rig() as (t, peers):
        calls0, writes0 = t.fanout_open_calls, t.fanout_open_writes
        data = _payloads(1, seed=3)[0]
        sids = await _opened(t, peers, data, True)
        for p, sid in zip(peers, sids):
            assert await _until(lambda: sid in p.rx.fins), p.kind
            assert p.rx.data(sid) == data, p.kind
        assert t.fanout_open_calls - calls0 == 1
        assert t.fanout_open_writes - writes0 == len(peers)


@pytest.mark.asyncio
async def test_opened_streams_join_a_destset():
    async with _rig() as (t, peers):
        sids = await _opened(t, peers, b"head", False)
        ds = DestSet(t)
        for p, sid in zip(peers, sids):
            assert ds.add(p.srv, sid) is not None, p.kind
        body = b"body" * 2000
        assert t.fanout(ds, body, True) is None
        for p, sid in zip(peers, sids):
            assert await _until(lambda: sid in p.rx.fins), p.kind
            assert p.rx.data(sid) == b"head" + body, p.kind


@pytest.mark.asyncio
async def test_priority_and_chain_apply_to_raw_quic_streams():
    async with _rig(n_quic=2, n_wt=0) as (t, peers):
        keys = ("set_priority_applied", "set_chain_applied",
                "set_priority_rejected", "set_chain_rejected")
        c0 = t.counters
        plain = await _opened(t, peers, b"plain", True)
        set_ = await _opened(t, peers, b"pc" * 100, True, priority=5,
                             chain=11, order=2)
        for p, a, b in zip(peers, plain, set_):
            assert await _until(lambda: {a, b} <= p.rx.fins)
        c1 = t.counters
        assert [c1[k] - c0[k] for k in keys] == [2, 2, 0, 0]


@pytest.mark.asyncio
async def test_closed_or_too_large_is_refused_per_connection():
    async with _rig() as (t, peers):
        srvs = [p.srv for p in peers]
        big = b"b" * (max(getattr(s._configuration, "stream_ring_cap", 0)
                          if p.kind == "quic" else s.stream_ring_cap
                          for p, s in zip(peers, srvs)) + 1)
        nxt = [s._next_uni_id for s, p in zip(srvs, peers) if p.kind == "quic"]
        assert t.fanout_open(srvs, big) == [
            (i, FANOUT_TOO_LARGE) for i in range(len(peers))]
        assert nxt == [s._next_uni_id for s, p in zip(srvs, peers)
                       if p.kind == "quic"]
        # quic 1 and wt 3 close.
        peers[1].client.close()
        peers[3].client.close()
        assert await _until(lambda: srvs[1]._closed and srvs[3].session_closed)
        ids = {}
        assert t.fanout_open(srvs, b"live", True,
                             on_created=lambda i, s: ids.__setitem__(i, s)) == [
            (1, FANOUT_GONE), (3, FANOUT_GONE)]
        assert await _until(lambda: sorted(ids) == [0, 2]), ids
        for i in (0, 2):
            assert await _until(lambda: ids[i] in peers[i].rx.fins), i
            assert peers[i].rx.data(ids[i]) == b"live"
        await asyncio.sleep(0)
