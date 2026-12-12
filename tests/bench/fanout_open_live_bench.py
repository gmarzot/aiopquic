"""fanout_open() with the worker running: N raw QUIC clients on one shared
client engine. Each call opens a new uni stream on every connection and writes
one object with FIN, as for one-object groups (audio), paced like media; the
same through one open and send_stream_data() per connection. Arms run in
alternating phases.

    python tests/bench/fanout_open_live_bench.py --dests 50 500 --rate 46.875

Reports per arm: call time (median, p99), TX events pushed per call, the
server network thread's CPU per call (Linux only), refusals, and the share of
bytes the clients received.
"""
import argparse
import asyncio
import contextlib
import os
import statistics as st
import sys
import time

from aiopquic.asyncio.client import QuicClientEngine, connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

try:
    from .fanout_live_bench import ALPN, SNI, _cpu_us, _q, _tids
except ImportError:
    from fanout_live_bench import ALPN, SNI, _cpu_us, _q, _tids


class _Client(QuicConnectionProtocol):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.bytes = 0

    def quic_event_received(self, ev):
        if isinstance(ev, StreamDataReceived):
            self.bytes += len(ev.data)


async def run(n, size, rate, calls, rounds, certs, port):
    srv_conns = []

    def create_protocol(conn, stream_handler=None):
        srv_conns.append(conn)
        return QuicConnectionProtocol(conn, stream_handler=stream_handler)
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    cfg.max_connections = n + 16
    cfg.load_cert_chain(f"{certs}/cert.pem", f"{certs}/key.pem")
    tids0 = _tids()
    server = await serve_dispatch("127.0.0.1", port, configuration=cfg,
                                  create_protocol=create_protocol,
                                  wt_path="/wt", wt_handler=lambda s: None)
    new = _tids() - tids0
    srv_tid = new.pop() if len(new) == 1 else None
    engine = QuicClientEngine(max_connections=n + 16)
    clients = []
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=f"{certs}/test-ca.crt")
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(n):
                clients.append(await stack.enter_async_context(connect(
                    "127.0.0.1", port, configuration=ccfg,
                    create_protocol=_Client, engine=engine)))
            deadline = time.monotonic() + 30
            while (len(srv_conns) < n or not all(c._cnx_ptr for c in srv_conns)):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{len(srv_conns)}/{n} connections")
                await asyncio.sleep(0.01)
            t = server.transports[0]
            data = b"\xab" * size
            gap = 0 if rate <= 0 else 1.0 / rate

            def fanout_open():
                return [code for _i, code in
                        t.fanout_open(srv_conns, data, True, priority=5) or ()]

            def per_conn():
                refused = []
                for c in srv_conns:
                    sid = c.get_next_available_stream_id(is_unidirectional=True)
                    try:
                        c.send_stream_data(sid, data, True, priority=5)
                    except Exception:
                        refused.append("per-conn")
                return refused

            arms = {"fanout_open": fanout_open, "per_conn": per_conn}
            stats = {a: {"ns": [], "events": [], "cpu": [], "refused": {}}
                     for a in arms}
            sent = 0
            for r in range(rounds):
                for name in (list(arms) if r % 2 == 0 else list(arms)[::-1]):
                    s, fn = stats[name], arms[name]
                    cpu0 = srv_tid and _cpu_us(srv_tid)
                    for _ in range(calls):
                        e0 = t.counters["tx_event_ring_pushes"]
                        t0 = time.perf_counter_ns()
                        refused = fn()
                        s["ns"].append(time.perf_counter_ns() - t0)
                        s["events"].append(t.counters["tx_event_ring_pushes"] - e0)
                        for code in refused:
                            s["refused"][code] = s["refused"].get(code, 0) + 1
                        await asyncio.sleep(gap)
                    await asyncio.sleep(0.2)
                    cpu1 = srv_tid and _cpu_us(srv_tid)
                    if cpu0 and cpu1:
                        s["cpu"].append((cpu1 - cpu0) / calls)
                    sent += calls
            await asyncio.sleep(0.5)
            rx = sum(c.bytes for c in clients) / (sent * n * size)
            for name, s in stats.items():
                ns = sorted(s["ns"])
                cpu = (f"{st.median(s['cpu']):>8.0f}" if s["cpu"] else f"{'-':>8}")
                print(f"{n:>5} {size:>5} {rate:>7} {name:>11} "
                      f"{st.median(ns) / 1e3:>9.1f} {_q(ns, .99) / 1e3:>9.1f} "
                      f"{st.median(s['events']):>7.0f} {cpu} {s['refused']} "
                      f"rx={rx:.2f}", flush=True)
    finally:
        engine.close()
        server.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dests", type=int, nargs="+", default=[50, 500])
    ap.add_argument("--size", type=int, default=350)
    ap.add_argument("--rate", type=float, default=46.875,
                    help="calls/s; 0 = back to back")
    ap.add_argument("--calls", type=int, default=150, help="calls per arm per round")
    ap.add_argument("--rounds", type=int, default=4)
    ap.add_argument("--certs", default=os.path.join(
        os.path.dirname(__import__("aiopquic").__file__), "..", "..",
        "third_party", "picoquic", "certs"))
    ap.add_argument("--port", type=int, default=24851)
    a = ap.parse_args()
    print(f"{'dests':>5} {'size':>5} {'rate':>7} {'arm':>11} {'p50us':>9} "
          f"{'p99us':>9} {'events':>7} {'srv cpu':>8} refusals", flush=True)
    for i, n in enumerate(a.dests):
        asyncio.run(run(n, a.size, a.rate, a.calls, a.rounds, a.certs,
                        a.port + i))


if __name__ == "__main__":
    sys.exit(main())
