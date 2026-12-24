"""use_af_xdp asks a server's network thread for picoquic's AF_XDP copy-mode
TX. Where AF_XDP can't open (no privileges, no usable interface) or can't
take a datagram (loopback, another interface), it goes out by sendmsg and
counts in af_xdp_fallbacks; data flows either way."""
import asyncio
import json
import os
import select
import shutil
import signal
import ssl
import subprocess
import sys

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio import QuicConnectionProtocol, connect, serve
from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import (
    StreamDataReceived, WebTransportNewStream, WebTransportStreamDataReceived,
)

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
AF_XDP = "AF_XDP copy (GSO as TX batch)"
REPLY = 256 * 1024
WORKERS = 3

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="workers > 1 needs Linux")


def _started(**kw):
    t = TransportContext()
    t.start(port=next_port(), cert_file=CERT_FILE, key_file=KEY_FILE,
            alpn=ALPN, **kw)
    return t


def _requested(transport):
    """A method and a reason: AF_XDP in use, or sendmsg with why not."""
    method, reason = transport.tx_method
    assert method in (AF_XDP, "sendmsg")
    assert reason and reason != "not requested"
    if method == "sendmsg":
        assert transport.af_xdp_fallbacks == 0
    return method, reason


@pytest.mark.parametrize("env, arg, requested", [
    (None, None, False), (None, False, False), ("1", None, True),
    ("1", False, False), ("0", True, True)])
def test_the_argument_wins_over_the_environment(monkeypatch, env, arg,
                                                requested):
    if env is None:
        monkeypatch.delenv("AIOPQUIC_AF_XDP", raising=False)
    else:
        monkeypatch.setenv("AIOPQUIC_AF_XDP", env)
    t = _started(is_client=False, use_af_xdp=arg)
    try:
        if requested:
            _requested(t)
        else:
            assert t.tx_method == ("sendmsg", "not requested")
            assert t.af_xdp_kick_failures == 0
            assert t.af_xdp_fallbacks == 0
    finally:
        t.stop()


def test_a_client_ignores_the_environment(monkeypatch):
    monkeypatch.setenv("AIOPQUIC_AF_XDP", "1")
    t = TransportContext()
    t.start(port=0, alpn=ALPN, is_client=True)
    try:
        assert t.tx_method == ("sendmsg", "not requested")
    finally:
        t.stop()


def test_the_method_is_logged_at_start(caplog):
    caplog.set_level("INFO", logger="aiopquic")
    t = _started(is_client=False, use_af_xdp=True)
    try:
        method, reason = _requested(t)
        assert f"TX method {method} ({reason})" in caplog.text
    finally:
        t.stop()


class _Replier(QuicConnectionProtocol):
    """Replies REPLY bytes to each finished stream."""

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived) and event.end_stream:
            asyncio.get_running_loop().create_task(self._reply(event.stream_id))

    async def _reply(self, sid):
        await self._quic.send_stream_data_drained(sid, b"r" * REPLY,
                                                  end_stream=True)


class _Fetcher(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.got = 0
        self.done = asyncio.get_running_loop().create_future()

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.got += len(event.data)
            if event.end_stream and not self.done.done():
                self.done.set_result(self.got)


async def _fetch(port):
    ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE)
    async with connect("127.0.0.1", port, configuration=ccfg,
                       create_protocol=_Fetcher) as client:
        sid = client._quic.get_next_available_stream_id()
        client._quic.send_stream_data(sid, b"GET\r\n", end_stream=True)
        assert await asyncio.wait_for(client.done, 10) == REPLY


@pytest.mark.parametrize("workers", [1, pytest.param(WORKERS, marks=linux_only)])
async def test_raw_quic_workers_report_and_deliver(workers):
    port, seen = next_port(), []

    def factory(conn, stream_handler=None):
        seen.append(id(conn._transport))
        return _Replier(conn, stream_handler=stream_handler)

    scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                             use_af_xdp=True)
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=scfg,
                         create_protocol=factory, workers=workers)
    try:
        assert len(server.transports) == workers
        for t in server.transports:
            _requested(t)
        for _ in range(8 * workers):
            await _fetch(port)
        assert set(seen) == {id(t) for t in server.transports}
    finally:
        server.close()


@linux_only
async def test_webtransport_workers_report_and_deliver():
    port, seen = next_port(), []

    def handler(session):
        seen.append(id(session._transport))

        async def send():
            sid = await session.create_stream(bidir=False)
            await session.send_stream_data_drained(sid, b"r" * REPLY,
                                                   end_stream=True)
        asyncio.get_running_loop().create_task(send())

    scfg = QuicConfiguration(is_client=False, use_af_xdp=True)
    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler, cert_file=CERT_FILE,
        key_file=KEY_FILE, configuration=scfg, workers=WORKERS)
    try:
        assert len(server.transports) == WORKERS
        for t in server.transports:
            _requested(t)
        for _ in range(8 * WORKERS):
            async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                            ca_file=CA_FILE) as wt:
                got = 0
                async with asyncio.timeout(10):
                    async for ev in wt.events():
                        if isinstance(ev, WebTransportNewStream):
                            async for sev in wt.receive_stream_data(ev.stream_id):
                                if isinstance(sev, WebTransportStreamDataReceived):
                                    got += len(sev.data)
                            break
                assert got == REPLY
        assert set(seen) == {id(t) for t in server.transports}
    finally:
        server.close()


def test_a_stopped_transport_reports_sendmsg():
    t = _started(is_client=False, use_af_xdp=True)
    t.stop()
    assert t.tx_method == ("sendmsg", "")
    assert t.af_xdp_kick_failures == 0
    assert t.af_xdp_fallbacks == 0


# Privileged cases: a server in its own network namespace sends by AF_XDP over
# a veth pair. Run by hand as root with AIOPQUIC_AF_XDP_PRIV=1.
privileged = pytest.mark.skipif(
    not (sys.platform.startswith("linux") and os.geteuid() == 0
         and shutil.which("ip") and os.environ.get("AIOPQUIC_AF_XDP_PRIV") == "1"),
    reason="needs root, iproute2 and AIOPQUIC_AF_XDP_PRIV=1")

_SERVER = r"""
import asyncio, json, os, signal, sys
from aiopquic.asyncio import QuicConnectionProtocol, serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

def udp_out():
    with open("/proc/net/snmp") as f:
        rows = [ln.split() for ln in f if ln.startswith("Udp:")]
    return int(rows[1][rows[0].index("OutDatagrams")])

class Replier(QuicConnectionProtocol):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.buf = {}

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.buf[event.stream_id] = self.buf.get(event.stream_id, b"") + bytes(event.data)
            if event.end_stream:
                size = int(self.buf.pop(event.stream_id))
                asyncio.get_running_loop().create_task(self.reply(event.stream_id, size))

    async def reply(self, sid, size):
        chunk = b"r" * min(size, 1 << 20)
        while size:
            n = min(size, len(chunk))
            size -= n
            await self._quic.send_stream_data_drained(sid, chunk[:n], end_stream=size == 0)

def snapshot(ts):
    while True:
        fb = sum(t.af_xdp_fallbacks for t in ts)
        out = udp_out()
        if fb == sum(t.af_xdp_fallbacks for t in ts):
            return {"fallbacks": fb, "out_datagrams": out}

async def main(workers, port, cert, key):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=["afx"], use_af_xdp=True)
    cfg.load_cert_chain(cert, key)
    server = await serve("0.0.0.0", port, configuration=cfg, create_protocol=Replier,
                         workers=workers)
    ts = server.transports
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGUSR1, lambda: print(json.dumps(snapshot(ts)), flush=True))
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    print(json.dumps({"methods": [t.tx_method[0] for t in ts]}), flush=True)
    await stop.wait()
    server.close()

asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]))
"""

_CLIENT = r"""
import asyncio, json, ssl, sys
from aiopquic.asyncio import QuicConnectionProtocol, connect
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

class Fetcher(QuicConnectionProtocol):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.got, self.fut = {}, {}

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            sid = event.stream_id
            self.got[sid] = self.got.get(sid, 0) + len(event.data)
            if event.end_stream and not self.fut[sid].done():
                self.fut[sid].set_result(self.got[sid])

async def one(host, port, reqs, size):
    cfg = QuicConfiguration(is_client=True, alpn_protocols=["afx"],
                            verify_mode=ssl.CERT_NONE)
    total = 0
    async with connect(host, port, configuration=cfg, create_protocol=Fetcher) as c:
        for _ in range(reqs):
            sid = c._quic.get_next_available_stream_id()
            c.fut[sid] = asyncio.get_running_loop().create_future()
            c._quic.send_stream_data(sid, str(size).encode(), end_stream=True)
            total += await asyncio.wait_for(c.fut[sid], 30)
    return total

async def main(host, port, conns, reqs, size):
    got = await asyncio.gather(*(one(host, port, reqs, size) for _ in range(conns)))
    print(json.dumps({"expected": conns * reqs * size, "delivered": sum(got)}), flush=True)

asyncio.run(main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]),
                 int(sys.argv[5])))
"""


def _ip(*args):
    subprocess.run(["ip", *args], check=True, capture_output=True)


@pytest.fixture
def veth_rig():
    """Namespaces srv, cli and far: srv's default route is a 4-queue veth
    to cli (10.77.0.0/24); a second veth reaches far (10.78.0.0/24)."""
    tag = f"afx{os.getpid()}"
    ns = {k: f"{tag}{k}" for k in ("srv", "cli", "far")}
    for n in ns.values():
        _ip("netns", "add", n)
    try:
        _ip("link", "add", "afxs", "netns", ns["srv"], "numtxqueues", "4",
            "numrxqueues", "4", "type", "veth", "peer", "name", "afxc",
            "netns", ns["cli"], "numtxqueues", "4", "numrxqueues", "4")
        _ip("link", "add", "afxs2", "netns", ns["srv"], "type", "veth", "peer",
            "name", "afxc2", "netns", ns["far"])
        for n, dev, addr in ((ns["srv"], "afxs", "10.77.0.1/24"),
                             (ns["cli"], "afxc", "10.77.0.2/24"),
                             (ns["srv"], "afxs2", "10.78.0.1/24"),
                             (ns["far"], "afxc2", "10.78.0.2/24")):
            _ip("-n", n, "addr", "add", addr, "dev", dev)
            _ip("-n", n, "link", "set", dev, "up")
            _ip("-n", n, "link", "set", "lo", "up")
        _ip("-n", ns["srv"], "route", "add", "default", "via", "10.77.0.2")
        yield ns
    finally:
        for n in ns.values():
            subprocess.run(["ip", "netns", "del", n], capture_output=True)


class _NsServer:
    def __init__(self, ns, workers, tmp_path):
        import aiopquic
        src = tmp_path / "srv.py"
        src.write_text(_SERVER)
        (tmp_path / "cli.py").write_text(_CLIENT)
        self.env = dict(os.environ, PYTHONPATH=os.path.dirname(
            os.path.dirname(aiopquic.__file__)))
        self.cli = str(tmp_path / "cli.py")
        self.proc = subprocess.Popen(
            ["ip", "netns", "exec", ns, sys.executable, str(src), str(workers),
             "4999", CERT_FILE, KEY_FILE],
            stdout=subprocess.PIPE, text=True, env=self.env)
        try:
            self.methods = self._line(30)["methods"]
        except BaseException:
            self.stop()
            raise

    def _line(self, timeout):
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        assert ready, "server gave no answer"
        return json.loads(self.proc.stdout.readline())

    def snapshot(self):
        self.proc.send_signal(signal.SIGUSR1)
        return self._line(10)

    def fetch(self, ns, host, conns, reqs, size):
        out = subprocess.run(
            ["ip", "netns", "exec", ns, sys.executable, self.cli, host, "4999",
             str(conns), str(reqs), str(size)],
            capture_output=True, text=True, env=self.env, timeout=120)
        got = json.loads(out.stdout.strip().splitlines()[-1])
        assert got["delivered"] == got["expected"] > 0
        return got

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


@privileged
@pytest.mark.parametrize("workers", [1, 3])
def test_a_bulk_burst_stays_on_af_xdp(veth_rig, tmp_path, workers):
    server = _NsServer(veth_rig["srv"], workers, tmp_path)
    try:
        assert server.methods == [AF_XDP] * workers
        before = server.snapshot()
        for _ in range(3):
            server.fetch(veth_rig["cli"], "10.77.0.1", 8 * workers, 8, 1 << 20)
        after = server.snapshot()
        assert after["fallbacks"] - before["fallbacks"] == 0
        assert after["out_datagrams"] - before["out_datagrams"] == 0
    finally:
        server.stop()


@privileged
def test_fallbacks_match_the_kernels_count(veth_rig, tmp_path):
    server = _NsServer(veth_rig["srv"], 1, tmp_path)
    try:
        assert server.methods == [AF_XDP]
        before = server.snapshot()
        server.fetch(veth_rig["cli"], "10.77.0.1", 4, 4, 1 << 20)
        server.fetch(veth_rig["far"], "10.78.0.1", 4, 4, 1 << 20)
        after = server.snapshot()
        sent_by_sendmsg = after["out_datagrams"] - before["out_datagrams"]
        assert sent_by_sendmsg > 100
        assert after["fallbacks"] - before["fallbacks"] == sent_by_sendmsg
    finally:
        server.stop()
