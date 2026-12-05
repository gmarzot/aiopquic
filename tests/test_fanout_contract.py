"""The public fanout contract, stable for 0.8.x: aiopquic.fanout's DestSet
and FANOUT_* codes, TransportContext.fanout() and fanout_datagram().

Behaviour only, so it holds whatever the fanout internals. A return of
None means every destination admitted the write, not that it was
delivered."""
import asyncio
import time

import pytest

from aiopquic._binding._transport import (
    TransportContext, _fanout_fail_marks, _fanout_owed, _hold_tx_wake,
)
from aiopquic.fanout import DestSet, FANOUT_GONE, FANOUT_RING_FULL
from aiopquic.quic.configuration import QuicConfiguration

try:
    from .test_fanout import ALPN, _rig, _until, pytestmark  # noqa: F401
except ImportError:
    from test_fanout import ALPN, _rig, _until, pytestmark  # noqa: F401

RING_CAP = 64 * 1024


async def _opened(ds, peer):
    sid = await peer.open_stream()
    ix = ds.add(peer.srv, sid)
    assert ix is not None, peer.kind
    return sid, ix


@pytest.mark.asyncio
async def test_one_call_writable_full_gone_and_readded():
    srv = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    srv.stream_ring_cap = RING_CAP
    async with _rig(server_cfg=srv) as (t, peers):
        full, ok, fin, readd = peers      # quic, quic, wt, wt
        ds = DestSet(t)
        s_full, i_full = await _opened(ds, full)
        s_ok, i_ok = await _opened(ds, ok)
        s_fin, i_fin = await _opened(ds, fin)
        _, stale = await _opened(ds, readd)
        # A removed index stays stale once its slot is reused.
        assert ds.remove(stale) is True
        s_readd, i_readd = await _opened(ds, readd)
        assert i_readd != stale
        assert ds.remove(stale) is False
        assert len(ds) == 4 and ds.stream_id(i_readd) == s_readd
        # Another writer ends the stream.
        fin.srv.send_stream_data(s_fin, b"own", end_stream=True)
        for p, sid in ((full, s_full), (ok, s_ok), (readd, s_readd)):
            assert await _until(lambda: p.rx.data(sid) == b"H"), p.kind
        await asyncio.sleep(0.05)
        # With the worker asleep, a full ring stays full.
        deadline = time.monotonic() + 2.0
        while not _hold_tx_wake(t):
            assert time.monotonic() < deadline, "worker never went idle"
            await asyncio.sleep(0.001)
        sc = full.srv._stream_ctxs[s_full]
        fill = b"f" * (RING_CAP - t.tx_data_ring_used(sc))
        full.srv.send_stream_data(s_full, fill)
        chunk = bytes(range(256)) * 128
        assert sorted(t.fanout(ds, chunk)) == sorted(
            [(i_full, FANOUT_RING_FULL), (i_fin, FANOUT_GONE)])
        # Wake the server's worker with an inbound packet.
        cq = ok.client._quic
        cq.send_stream_data(cq.get_next_available_stream_id(), b"wake")
        assert ds.remove(i_fin) is True
        assert t.fanout(ds, b"", True) is None
        for p, sid, want in ((full, s_full, b"H" + fill),
                             (ok, s_ok, b"H" + chunk),
                             (readd, s_readd, b"H" + chunk),
                             (fin, s_fin, b"Hown")):
            assert await _until(lambda: sid in p.rx.fins), (
                p.kind, len(p.rx.data(sid)))
            assert p.rx.data(sid) == want, p.kind
        with pytest.raises(ValueError):
            TransportContext().fanout(ds, b"x")


@pytest.mark.asyncio
async def test_failed_mark_after_commit_is_owed_not_refused():
    async with _rig() as (t, peers):
        ds = DestSet(t)
        dests = [(p, (await _opened(ds, p))[0]) for p in peers]
        for p, sid in dests:
            assert await _until(lambda: p.rx.data(sid) == b"H"), p.kind
        await asyncio.sleep(0.05)
        _fanout_fail_marks(t, 1000)
        data = b"owed" * 500
        assert t.fanout(ds, data) is None
        _fanout_fail_marks(t, 0)
        assert _fanout_owed(t) >= 1
        # Admitted, not delivered: nothing told the worker.
        await asyncio.sleep(0.1)
        for p, sid in dests:
            assert p.rx.data(sid) == b"H", p.kind
        assert t.fanout(ds, b"", True) is None
        assert _fanout_owed(t) == 0
        for p, sid in dests:
            assert await _until(lambda: sid in p.rx.fins), p.kind
            assert p.rx.data(sid) == b"H" + data, p.kind


@pytest.mark.asyncio
async def test_datagram_writable_gone_and_readded():
    async with _rig() as (t, peers):
        ok, gone, readd = peers[0], peers[1], peers[2]   # quic, quic, wt
        ds = DestSet(t, datagram=True)
        assert ds.add_datagram(ok.srv) is not None
        i_gone = ds.add_datagram(gone.srv)
        stale = ds.add_datagram(readd.srv)
        assert ds.remove(stale) is True
        i_readd = ds.add_datagram(readd.srv)
        assert i_readd != stale and ds.remove(stale) is False
        assert len(ds) == 3
        gone.client.close()
        assert await _until(lambda: t.fanout_datagram(ds, b"probe")
                            == [(i_gone, FANOUT_GONE)])
        d = b"contract" * 20
        assert t.fanout_datagram(ds, d) == [(i_gone, FANOUT_GONE)]
        for p in (ok, readd):
            assert await _until(lambda: d in p.rx.dgrams), p.kind
        assert d not in gone.rx.dgrams
