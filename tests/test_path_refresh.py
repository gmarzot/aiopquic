"""path_refresh_interval: the network thread refreshes every connection's
path_quality() snapshot once per interval, a batch of connections per loop
pass, so a read needs no round trip. Off by default: each read asks the
thread for a snapshot.
"""
import asyncio
import contextlib
import math
import os
import ssl
import time

import pytest

from aiopquic._binding._transport import (
    TransportContext, _litmus_path_snap, _path_sweep_sim,
)
from aiopquic.asyncio.client import QuicClientEngine, connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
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
BATCH_MAX = 64      # AIOPQUIC_PATH_SWEEP_BATCH_MAX
SLACK = 0.25        # seconds a busy test host may add to an interval

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


class Server(QuicConnectionProtocol):
    all = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Server.all.append(self)


def _cfg(is_client, refresh=None, **kw):
    cfg = QuicConfiguration(is_client=is_client, alpn_protocols=[ALPN],
                            path_refresh_interval=refresh, idle_timeout=30, **kw)
    if is_client:
        cfg.verify_mode = ssl.CERT_NONE
    else:
        cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


async def _serve(refresh=None, **kw):
    port = next_port()
    Server.all = []
    server = await serve("127.0.0.1", port, configuration=_cfg(False, refresh, **kw),
                         create_protocol=Server)
    return port, server


async def _eventually(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


def _pushes(quic):
    return quic._transport.counters["tx_event_ring_pushes"]


def _age(q):
    """Seconds since the snapshot was taken: picoquic time is
    CLOCK_MONOTONIC (time.monotonic() differs on macOS)."""
    return time.clock_gettime(time.CLOCK_MONOTONIC) - q["time_us"] / 1e6


# -- configuration ---------------------------------------------------------

def test_off_by_default():
    assert QuicConfiguration().path_refresh_interval is None


@pytest.mark.parametrize("value", [0.001, 0.5, 2, 3600])
def test_interval_accepted(value):
    assert QuicConfiguration(path_refresh_interval=value).path_refresh_interval == value


@pytest.mark.parametrize("value", [0, -1, 3601, True, "2", math.nan, math.inf])
def test_interval_invalid_rejected(value):
    with pytest.raises(ValueError):
        QuicConfiguration(path_refresh_interval=value)


@pytest.mark.parametrize("value", [-1.0, 3601.0, math.nan])
def test_start_rejects_interval_out_of_range(value):
    ctx = TransportContext()
    with pytest.raises(ValueError):
        ctx.start(alpn="h3", path_refresh_interval=value)
    assert not ctx.started


# -- reads -----------------------------------------------------------------

@pytest.mark.parametrize("fresh", [False, True])
async def test_off_every_read_asks_the_thread(fresh):
    port, server = await _serve()
    try:
        async with connect("127.0.0.1", port, configuration=_cfg(True)) as client:
            quic = client._quic
            before = _pushes(quic)
            for _ in range(5):
                t = quic.path_quality(fresh=fresh)["time_us"]
                await _eventually(lambda: quic.path_quality(fresh=fresh)["time_us"] > t)
            # Each newer snapshot answered a request.
            assert _pushes(quic) - before >= 5
            counters = quic._transport.counters
            assert (counters["path_walks"], counters["path_sweep_steps"]) == (0, 0)
    finally:
        server.close()


async def test_on_reads_make_no_round_trip():
    refresh = 0.3
    port, server = await _serve(refresh)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, refresh)) as client:
            quic = client._quic
            await asyncio.sleep(refresh)
            before = _pushes(quic)
            times, ages = set(), []
            loop = asyncio.get_running_loop()
            end = loop.time() + 4 * refresh
            while loop.time() < end:
                q = quic.path_quality()
                times.add(q["time_us"])
                ages.append(_age(q))
                await asyncio.sleep(0.01)
            assert _pushes(quic) == before
            assert len(times) >= 3, sorted(times)
            assert max(ages) < refresh + SLACK, max(ages)
            sq = Server.all[0]._quic.path_quality()
            assert _age(sq) < refresh + SLACK, sq
    finally:
        server.close()


async def test_on_fresh_asks_for_a_new_snapshot():
    # Five fresh reads each followed by a newer snapshot within 0.15 s: a
    # 2 s sweep cannot account for them.
    refresh = 2.0
    port, server = await _serve(refresh)
    try:
        async with connect("127.0.0.1", port,
                           configuration=_cfg(True, refresh)) as client:
            quic = client._quic
            before = _pushes(quic)
            for _ in range(5):
                t = quic.path_quality(fresh=True)["time_us"]
                await _eventually(lambda: quic.path_quality()["time_us"] > t, 0.15)
                assert _age(quic.path_quality()) < 0.15
            assert _pushes(quic) - before == 5
            # One request outstanding at most: a call asks again only once
            # the last is answered, which shows as a newer snapshot.
            before = _pushes(quic)
            seen = {quic.path_quality(fresh=True)["time_us"] for _ in range(100)}
            assert 1 <= _pushes(quic) - before <= len(seen), seen
    finally:
        server.close()


# -- the sweep ---------------------------------------------------------------

async def _open_many(engine, port, n, cfg, stack, wave=50):
    clients = []
    for i in range(0, n, wave):
        clients += await asyncio.gather(*(
            stack.enter_async_context(
                connect("127.0.0.1", port, configuration=cfg, engine=engine))
            for _ in range(min(wave, n - i))))
    return clients


@pytest.mark.parametrize("n,interval,period", [
    (3000, 2.0, 0.0265),    # 37.7 passes/s
    (681, 2.0, 0.033),
    (3000, 0.5, 0.008),     # 48 a pass
    (3000, 2.0, 0),         # a pass at each due time
])
def test_schedule_keeps_its_interval_with_few_passes(n, interval, period):
    # The loop may pass less often than the 8-connection steps need: a pass
    # then takes what the schedule has passed, up to 64.
    us = int(interval * 1e6)
    gap, visits = _path_sweep_sim(n, us, int(period * 1e6), 10 * us)
    assert 0 < gap <= 1.5 * us, (gap, visits)
    assert abs(visits / 10 - n) <= 0.1 * n, visits
    if period:
        # Eight a pass, whatever the lateness, falls behind.
        _, slow = _path_sweep_sim(n, us, int(period * 1e6), 10 * us, 8)
        assert slow / 10 < 0.9 * n, slow


async def test_many_connections_each_refreshed_within_an_interval():
    n = int(os.environ.get("AIOPQUIC_SWEEP_N", "1000"))
    refresh = 0.5
    port, server = await _serve(refresh, max_connections=n + 64)
    engine = QuicClientEngine()
    try:
        async with contextlib.AsyncExitStack() as stack:
            clients = await _open_many(engine, port, n, _cfg(True, refresh), stack)
            await _eventually(lambda: len(Server.all) == n, 60)
            ends = {"client": [c._quic for c in clients],
                    "server": [s._quic for s in Server.all]}
            await asyncio.sleep(refresh)
            c0 = {side: q[0]._transport.counters for side, q in ends.items()}
            t0 = time.monotonic()
            worst = dict.fromkeys(ends, 0.0)
            for _ in range(8):
                await asyncio.sleep(refresh / 2)
                for side, quics in ends.items():
                    age = max(_age(q.path_quality()) for q in quics)
                    worst[side] = max(worst[side], age)
            elapsed = time.monotonic() - t0
            for side, quics in ends.items():
                c1 = quics[0]._transport.counters
                rate = (c1["path_sweep_cnxs"] - c0[side]["path_sweep_cnxs"]) / elapsed
                print(f"\n[{side}] {n} connections: {rate:.0f} refreshed/s "
                      f"(want {n / refresh:.0f}), worst age {worst[side]:.3f} s, "
                      f"max batch {c1['path_sweep_max_batch']}")
                assert worst[side] <= 1.5 * refresh, (side, worst[side])
                assert abs(rate - n / refresh) <= 0.15 * n / refresh, (side, rate)
                assert c1["path_sweep_max_batch"] <= BATCH_MAX, c1
    finally:
        engine.close()
        server.close()


async def test_connections_opened_and_closed_during_walks():
    # A 5 ms sweep walks while waves of connections open and close; slots
    # are freed and reused under it. The survivors stay refreshed.
    refresh = 0.005
    port, server = await _serve(refresh, max_connections=1024)
    engine = QuicClientEngine()
    cfg = _cfg(True, refresh)
    try:
        async with contextlib.AsyncExitStack() as keep:
            kept = await _open_many(engine, port, 20, cfg, keep)
            for _ in range(8):
                async with contextlib.AsyncExitStack() as wave:
                    brief = await _open_many(engine, port, 40, cfg, wave, wave=40)
                    for c in brief[::3]:
                        assert c._quic.path_quality(), c
                    await asyncio.sleep(0.02)
            await asyncio.sleep(0.1)
            for c in kept:
                q = c._quic.path_quality()
                assert _age(q) < 0.1 + SLACK, q
            for s in Server.all[:20]:
                assert s._quic.path_quality()
            counters = kept[0]._quic._transport.counters
            assert counters["path_walks"] > 10, counters
            assert counters["path_sweep_max_batch"] <= BATCH_MAX, counters
    finally:
        engine.close()
        server.close()


def test_snapshot_reader_never_sees_a_torn_copy():
    torn, reads, busy = _litmus_path_snap(int(os.environ.get("AIOPQUIC_LITMUS_N",
                                                             "200000")))
    print(f"\n[seqlock] reads {reads} busy {busy}")
    assert torn == 0 and reads > 0, (torn, reads, busy)
