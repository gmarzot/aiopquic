"""fanout() with the worker running: N raw QUIC clients on one shared client
engine, one server uni stream each in one DestSet. Each call writes one object
to every stream, paced like media (streams drain and park between calls, so
each call re-arms them), or back to back.

    python tests/bench/fanout_live_bench.py --dests 500 1000 2000 4000 --rate 30

Reports per call: fanout() time (median, p99), TX events pushed, refusals by
code; and the same objects through per-stream send_stream_data on a second
stream of each connection, interleaved call by call. "srv cpu" is the server
network thread's CPU per call, both writes included (Linux only).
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
from aiopquic.fanout import DestSet
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

ALPN = "hq-interop"
SNI = "test.example.com"


async def _open(c):
    """A server uni stream with one byte written, waiting out a full ring."""
    sid = c.get_next_available_stream_id(is_unidirectional=True)
    while True:
        try:
            c.send_stream_data(sid, b"H")
            return sid
        except BufferError:
            await asyncio.sleep(0.001)


def _tids():
    try:
        return set(os.listdir("/proc/self/task"))
    except OSError:
        return set()


def _cpu_us(tid):
    """CPU time of thread tid in µs, at clock-tick resolution, or None."""
    try:
        with open(f"/proc/self/task/{tid}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) * 1e6 / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return None


def _q(v, p):
    return v[min(len(v) - 1, int(p * len(v)))]


class _Client(QuicConnectionProtocol):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.bytes = 0

    def quic_event_received(self, ev):
        if isinstance(ev, StreamDataReceived):
            self.bytes += len(ev.data)


async def run(n, size, rate, calls, certs, port):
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
            for i in range(n):
                clients.append(await stack.enter_async_context(connect(
                    "127.0.0.1", port, configuration=ccfg,
                    create_protocol=_Client, engine=engine)))
            deadline = time.monotonic() + 30
            while (len(srv_conns) < n or not all(c._cnx_ptr for c in srv_conns)):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"{len(srv_conns)}/{n} connections")
                await asyncio.sleep(0.01)
            t = server.transports[0]
            ds = DestSet(t)
            per, fan = [], []
            for c in srv_conns:
                fan.append((c, await _open(c)))
                per.append((c, await _open(c)))
            await asyncio.sleep(0.2)
            for c, sid in fan:
                ix = ds.add(c, sid)
                if ix is None:
                    raise RuntimeError("no fanout destination")
            data = b"\xab" * size
            fan_ns, per_ns, refused, events = [], [], {}, []
            gap = 0 if rate <= 0 else 1.0 / rate
            cpu0 = srv_tid and _cpu_us(srv_tid)
            for k in range(calls):
                e0 = t.counters["tx_event_ring_pushes"]
                t0 = time.perf_counter_ns()
                r = t.fanout(ds, data)
                fan_ns.append(time.perf_counter_ns() - t0)
                events.append(t.counters["tx_event_ring_pushes"] - e0)
                for _ix, code in (r or ()):
                    refused[code] = refused.get(code, 0) + 1
                t0 = time.perf_counter_ns()
                for c, sid in per:
                    try:
                        c.send_stream_data(sid, data)
                    except Exception:
                        refused["per-stream"] = refused.get("per-stream", 0) + 1
                per_ns.append(time.perf_counter_ns() - t0)
                await asyncio.sleep(gap)
            cpu1 = srv_tid and _cpu_us(srv_tid)
            cpu = (f"{(cpu1 - cpu0) / calls:>8.0f}" if cpu0 and cpu1
                   else f"{'-':>8}")
            await asyncio.sleep(0.5)
            got = sum(c.bytes for c in clients)
            want = 2 * size * calls * n
            fan_ns.sort()
            per_ns.sort()
            print(f"{n:>5} {size:>5} {rate:>4} "
                  f"{st.median(fan_ns) / 1e3:>9.1f} {_q(fan_ns, .99) / 1e3:>9.1f} "
                  f"{st.median(per_ns) / 1e3:>9.1f} {_q(per_ns, .99) / 1e3:>9.1f} "
                  f"{st.median(events):>7.0f} {cpu} {refused} rx={got / want:.2f}",
                  flush=True)
    finally:
        engine.close()
        server.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dests", type=int, nargs="+", default=[500, 1000, 2000, 4000])
    ap.add_argument("--size", type=int, default=1000)
    ap.add_argument("--rate", type=float, default=30.0, help="calls/s; 0 = back to back")
    ap.add_argument("--calls", type=int, default=300)
    ap.add_argument("--certs", default=os.path.join(
        os.path.dirname(__import__("aiopquic").__file__), "..", "..",
        "third_party", "picoquic", "certs"))
    ap.add_argument("--port", type=int, default=24811)
    a = ap.parse_args()
    print(f"{'dests':>5} {'size':>5} {'rate':>4} {'fan p50us':>9} {'fan p99us':>9} "
          f"{'per p50us':>9} {'per p99us':>9} {'events':>7} {'srv cpu':>8} refusals",
          flush=True)
    for i, n in enumerate(a.dests):
        asyncio.run(run(n, a.size, a.rate, a.calls, a.certs, a.port + i))


if __name__ == "__main__":
    sys.exit(main())
