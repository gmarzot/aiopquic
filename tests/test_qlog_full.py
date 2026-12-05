"""qlog records the whole connection, not only its first packets."""
import asyncio
import glob
import os

import pytest

from aiopquic import qlog
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.quic.configuration import QuicConfiguration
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

pytestmark = pytest.mark.skipif(
    not (os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)),
    reason="picoquic certs not found",
)

SIZE = 4 * 1024 * 1024
CHUNK = b"\x5a" * (256 * 1024)
# picoquic's largest packet: SIZE bytes take at least this many packets.
MIN_PACKETS = SIZE // 1536


async def _send(quic, sid):
    for _ in range(SIZE // len(CHUNK)):
        await quic.send_stream_data_drained(sid, CHUNK)
    await quic.send_stream_data_drained(sid, b"", end_stream=True)


def _sent(path, sid):
    """(packet_sent count, end offset of the FIN-carrying frame sent on sid)."""
    n_sent, fin_end = 0, None
    for ev in qlog.load(path):
        if ev["name"] != "quic:packet_sent":
            continue
        n_sent += 1
        for fr in ev["data"].get("frames") or []:
            if (fr.get("frame_type") == "stream" and fr.get("stream_id") == sid
                    and fr.get("fin")):
                fin_end = fr["offset"] + fr["raw"]["length"]
    return n_sent, fin_end


async def test_qlog_records_every_packet(tmp_path):
    """Each side sends SIZE bytes on one stream; both qlogs hold every
    packet that carried them, through the FIN."""
    port = next_port()
    tasks = set()
    got = {"server": 0, "client": 0}
    done = asyncio.Event()

    class Echo(QuicConnectionProtocol):
        def quic_event_received(self, ev):
            if isinstance(ev, StreamDataReceived):
                got["server"] += len(ev.data)
                if ev.end_stream:
                    t = asyncio.ensure_future(_send(self._quic, ev.stream_id))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)

    class Cli(QuicConnectionProtocol):
        def quic_event_received(self, ev):
            if isinstance(ev, StreamDataReceived):
                got["client"] += len(ev.data)
                if ev.end_stream:
                    done.set()

    scfg = QuicConfiguration(is_client=False, alpn_protocols=["hq-interop"],
                             qlog_dir=str(tmp_path))
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=scfg,
                         create_protocol=Echo)
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=["hq-interop"],
                                 server_name=SNI, cafile=CA_FILE,
                                 qlog_dir=str(tmp_path))
        async with connect("127.0.0.1", port, configuration=ccfg,
                           create_protocol=Cli) as cli:
            sid = cli._quic.get_next_available_stream_id()
            await _send(cli._quic, sid)
            await asyncio.wait_for(done.wait(), 30)
    finally:
        for t in list(tasks):
            t.cancel()
        server.close()
    assert got == {"server": SIZE, "client": SIZE}

    for side in ("client", "server"):
        [path] = glob.glob(os.path.join(str(tmp_path), f"*.{side}.qlog"))
        n_sent, fin_end = _sent(path, sid)
        assert n_sent >= MIN_PACKETS, f"{side}: {n_sent} packet_sent"
        assert fin_end == SIZE, f"{side}: FIN frame end {fin_end}"
