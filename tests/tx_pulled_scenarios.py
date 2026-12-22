"""Pulled-bytes accounting scenarios, run in a fresh process.

test_tx_pulled_counter.py runs each in a subprocess, so the process-wide
TX counters see only this scenario's traffic.

    python tests/tx_pulled_scenarios.py quic PORT CERT KEY
    python tests/tx_pulled_scenarios.py wt PORT CERT KEY
        A server with 3 workers answers requests from waves of clients
        while one client requests throughout; each wave's transports are
        destroyed while the others run. Once traffic stops, queued bytes
        are 0, pushed == pulled + discarded, the per-context pulled counters
        add up to the process total and the server's to the bytes it sent.

    python tests/tx_pulled_scenarios.py slots
        70 contexts: 64 own a slot, the rest share one. Pulls on each, then
        destroying and creating contexts, keep the total exact.

    python tests/tx_pulled_scenarios.py litmus
        Sums the slots while writer threads, on owned and shared slots, and
        a churn thread pull.

Each prints one JSON line of results and exits 0 when every check holds.
"""
import asyncio
import gc
import json
import os
import ssl
import sys

from aiopquic._binding._transport import (
    TransportContext, _tx_pulled_litmus, tx_data_bytes_queued,
)
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived, WebTransportNewStream

ALPN = "hq-interop"
SNI = "test.example.com"
REPLY = 256 * 1024
WORKERS = 3
WAVES = 3
CLIENTS = 6
REQUESTS = 3
SHARED = 64


def _totals():
    c = TransportContext().counters
    return (c['tx_data_bytes_pushed_total'], c['tx_data_bytes_pulled_total'],
            c['tx_data_bytes_discarded_total'])


def _pulled():
    return _totals()[1]


def _fail(msg, **info):
    print(json.dumps(dict(info, error=msg)))
    sys.exit(1)


class _Server(QuicConnectionProtocol):
    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            asyncio.get_running_loop().create_task(
                self._quic.send_stream_data_drained(
                    event.stream_id, b"r" * REPLY, end_stream=True))


class _Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending = {}

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            got, fut = self.pending[event.stream_id]
            got += len(event.data)
            self.pending[event.stream_id] = (got, fut)
            if event.end_stream:
                fut.set_result(got)

    async def request(self):
        sid = self._quic.get_next_available_stream_id()
        fut = asyncio.get_running_loop().create_future()
        self.pending[sid] = (0, fut)
        self._quic.send_stream_data(sid, b"GET /x\r\n", end_stream=True)
        assert await asyncio.wait_for(fut, 20) == REPLY


class _Quic:
    def __init__(self, port, cert, key):
        self.port, self.cert, self.key = port, cert, key

    async def serve(self):
        cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
        cfg.load_cert_chain(self.cert, self.key)
        return await serve("127.0.0.1", self.port, configuration=cfg,
                           create_protocol=_Server, workers=WORKERS)

    async def client(self, requests, stop=None):
        """Runs requests (or until stop is set); returns (transport, slot,
        requests made, its pulled bytes)."""
        cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                verify_mode=ssl.CERT_NONE)
        async with connect("127.0.0.1", self.port, configuration=cfg,
                           create_protocol=_Client) as c:
            t = c._quic._transport
            n = 0
            while (stop is None and n < requests) or (stop is not None and not stop.is_set()):
                await c.request()
                n += 1
            return t._tx_pull_slot, n, t.worker_prepare_to_send_pulled_bytes


class _Wt(_Quic):
    async def serve(self):
        async def stream(session, sid):
            async for _ in session.receive_stream_data(sid):
                pass
            await session.send_stream_data_drained(sid, b"r" * REPLY, end_stream=True)

        async def handler(session):
            async for ev in session.events():
                if isinstance(ev, WebTransportNewStream):
                    asyncio.get_running_loop().create_task(stream(session, ev.stream_id))

        return await serve_webtransport(
            "127.0.0.1", self.port, "/wt", handler=handler,
            cert_file=self.cert, key_file=self.key, workers=WORKERS)

    async def client(self, requests, stop=None):
        ca = os.path.join(os.path.dirname(self.cert), "test-ca.crt")
        async with connect_webtransport("127.0.0.1", self.port, "/wt", sni=SNI,
                                        ca_file=ca) as wt:
            t = wt._transport
            n = 0
            while (stop is None and n < requests) or (stop is not None and not stop.is_set()):
                sid = await wt.create_stream(bidir=True)
                wt.send_stream_data(sid, b"GET /x\r\n", end_stream=True)
                got = 0
                async for part in wt.receive_stream_data(sid):
                    got += len(part.data)
                assert got == REPLY, got
                n += 1
            return t._tx_pull_slot, n, t.worker_prepare_to_send_pulled_bytes


async def traffic(kind, port, cert, key):
    stack = (_Wt if kind == "wt" else _Quic)(port, cert, key)
    pushed0, pulled0, discarded0 = _totals()
    server = await stack.serve()
    try:
        workers = server.transports
        slots = [t._tx_pull_slot for t in workers]
        if len(set(slots)) != WORKERS or max(slots) >= SHARED:
            _fail("workers do not own distinct slots", slots=slots)
        stop = asyncio.Event()
        steady = asyncio.create_task(stack.client(0, stop))
        waves = []
        for _ in range(WAVES):
            waves.append(await asyncio.gather(
                *(stack.client(REQUESTS) for _ in range(CLIENTS))))
            gc.collect()
        stop.set()
        steady = await steady
        requests = steady[1] + sum(n for w in waves for _, n, _ in w)
        client_pulled = steady[2] + sum(p for w in waves for _, _, p in w)
        await asyncio.sleep(0.1)
        server_pulled = [t.worker_prepare_to_send_pulled_bytes for t in workers]
    finally:
        server.close()
    for _ in range(500):
        if tx_data_bytes_queued() == 0:
            break
        await asyncio.sleep(0.01)
    pushed, pulled, discarded = _totals()
    info = dict(
        requests=requests, slots=slots, server_pulled=server_pulled,
        client_pulled=client_pulled, pushed=pushed - pushed0,
        pulled=pulled - pulled0, discarded=discarded - discarded0,
        queued=tx_data_bytes_queued(),
        wave_slots=[sorted(s for s, _, _ in w) for w in waves])
    if info["queued"] != 0:
        _fail("queued bytes stayed above 0", **info)
    if info["pushed"] != info["pulled"] + info["discarded"]:
        _fail("pushed != pulled + discarded", **info)
    if sum(server_pulled) != REPLY * requests:
        _fail("server contexts' pulled bytes != bytes sent", **info)
    if sum(server_pulled) + client_pulled != info["pulled"]:
        _fail("per-context pulled bytes do not add up to the total", **info)
    if sum(1 for p in server_pulled if p) < 2:
        _fail("traffic reached fewer than 2 workers", **info)
    if not set(info["wave_slots"][0]) & set(info["wave_slots"][1]):
        _fail("a later wave reused no slot", **info)
    print(json.dumps(info))


def slots():
    base = _pulled()
    ts = [TransportContext() for _ in range(70)]
    got = [t._tx_pull_slot for t in ts]
    owned = [s for s in got if s != SHARED]
    if len(owned) != 64 or len(set(owned)) != 64:
        _fail("64 contexts should own distinct slots", slots=got)
    added = 0
    for i, t in enumerate(ts):
        t._tx_pulled_add(1000 + i)
        added += 1000 + i
    if _pulled() - base != added:
        _fail("sum after pulls", diff=_pulled() - base, added=added)
    freed = sorted(t._tx_pull_slot for t in ts[::2] if t._tx_pull_slot != SHARED)
    del ts[::2]
    gc.collect()
    if _pulled() - base != added:
        _fail("destroying contexts changed the sum", diff=_pulled() - base)
    new = [TransportContext() for _ in range(len(freed) + 2)]
    reused = sorted(t._tx_pull_slot for t in new[:len(freed)])
    if reused != freed or any(t._tx_pull_slot != SHARED for t in new[len(freed):]):
        _fail("freed slots not handed out again", freed=freed,
              got=[t._tx_pull_slot for t in new])
    for t in new:
        t._tx_pulled_add(7)
        added += 7
    for t in ts:
        t._tx_pulled_add(3)
        added += 3
    if _pulled() - base != added:
        _fail("sum after reuse", diff=_pulled() - base, added=added)
    del ts, new
    gc.collect()
    t = TransportContext()
    if t._tx_pull_slot != 0 or _pulled() - base != added:
        _fail("sum after destroying all", slot=t._tx_pull_slot,
              diff=_pulled() - base, added=added)
    print(json.dumps({"added": added, "reused": reused}))


def litmus():
    out = {}
    for owned, shared in ((4, 0), (3, 2)):
        bad, diff, sums = _tx_pulled_litmus(owned, shared, 5_000_000)
        out[f"{owned}+{shared}"] = (bad, diff, sums)
        if bad or diff:
            _fail("sum went back, ran ahead or ended off", results=out)
        if sums < 100:
            _fail("too few sums while writers ran", results=out)
    print(json.dumps(out))


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode in ("quic", "wt"):
        port, cert, key = sys.argv[2:5]
        asyncio.run(traffic(mode, int(port), cert, key))
    elif mode == "slots":
        slots()
    elif mode == "litmus":
        litmus()
    else:
        sys.exit(f"unknown mode {mode}")
