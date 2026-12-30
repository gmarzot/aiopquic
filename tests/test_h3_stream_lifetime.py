"""What an HTTP/3 server keeps of a client's streams, and when a CONNECT
stream ends its WebTransport session.

The client is raw QUIC with ALPN h3, so it can end streams in ways the
WebTransport client never does. The memory cases measure the resident size of
a fresh process:

    python tests/test_h3_stream_lifetime.py CASE PORT
"""
import asyncio
import gc
import os
import ssl
import subprocess
import sys

import pytest

from aiopquic.asyncio import connect
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.webtransport import serve_webtransport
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

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")

CLOSE_SESSION = 0x2843
BATCH = 32


def _varint(v):
    for size, tag in ((1, 0), (2, 1), (4, 2)):
        if v < 1 << (8 * size - 2):
            return (v | tag << (8 * size - 2)).to_bytes(size, "big")
    raise ValueError(v)


def _qint(value, prefix_bits, first):
    limit = (1 << prefix_bits) - 1
    if value < limit:
        return bytes([first | value])
    out = [first | limit]
    value -= limit
    while value >= 0x80:
        out.append(value & 0x7f | 0x80)
        value >>= 7
    return bytes(out + [value])


def _frame(kind, payload):
    return _varint(kind) + _varint(len(payload)) + payload


def _headers(method, path, *more):
    fields = [(b":method", method), (b":scheme", b"https"), (b":path", path),
              (b":authority", b"test.example.com"), *more]
    return _frame(1, b"\0\0" + b"".join(
        _qint(len(n), 3, 0x20) + n + _qint(len(v), 7, 0) + v for n, v in fields))


def _connect(path=b"/wt"):
    return _headers(b"CONNECT", path, (b":protocol", b"webtransport"))


class _H3Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.received = {}
        self.ended = set()

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.received[event.stream_id] = (
                self.received.get(event.stream_id, b"") + bytes(event.data))
            if event.end_stream:
                self.ended.add(event.stream_id)

    def send(self, sid, data, fin=False):
        self._quic.send_stream_data(sid, data, end_stream=fin)

    async def open_session(self, sid, path=b"/wt"):
        """Send a CONNECT and check that it is accepted."""
        self.send(sid, _connect(path))
        await _until(lambda: self.received.get(sid), f"the response on {sid}")
        reply = self.received[sid]
        # HEADERS, two-byte length, QPACK prefix, static entry 25: ":status: 200".
        assert reply[0] == 1 and reply[3:6] == b"\0\0\xd9", reply


async def _until(predicate, what, timeout=15.0):
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.005)
    except TimeoutError:
        raise AssertionError(f"timed out waiting for {what}") from None


def _client(port):
    return connect("127.0.0.1", port, create_protocol=_H3Client,
                   configuration=QuicConfiguration(
                       is_client=True, alpn_protocols=["h3"],
                       verify_mode=ssl.CERT_NONE))


def _serve(port, handler):
    return serve_webtransport("127.0.0.1", port, "/wt", handler=handler,
                              cert_file=CERT_FILE, key_file=KEY_FILE)


async def test_fin_alone_on_connect_ends_the_session():
    sessions = []
    port = next_port()
    server = await _serve(port, sessions.append)
    try:
        async with _client(port) as c:
            c.send(2, b"\x00" + _frame(4, b""))
            for n in range(3):
                sid = 4 * n
                await c.open_session(sid)
                await _until(lambda: len(sessions) == n + 1, "the session")
                c.send(sid, b"", fin=True)
                await _until(lambda: sessions[n].session_closed, "the close")
                event = sessions[n]._session_close_event
                assert not event.connection_closed
                assert (event.error_code, bytes(event.reason)) == (0, b"")
                # The application still holds the closed session.
                await _until(lambda: sid in c.ended, "the server's FIN")
    finally:
        server.close()


async def test_session_after_one_the_server_closed():
    sessions = []
    port = next_port()
    server = await _serve(port, sessions.append)
    try:
        async with _client(port) as c:
            c.send(2, b"\x00" + _frame(4, b""))
            for n in range(3):
                sid = 4 * n
                await c.open_session(sid)
                await _until(lambda: len(sessions) == n + 1, "the session")
                sessions[n].close(7, b"bye")
                await _until(lambda: sid in c.ended, "the server's FIN")
                c.send(sid, b"", fin=True)
                await _until(lambda: c._quic.stream_released(sid),
                             "the CONNECT stream to close")
    finally:
        server.close()


async def test_close_capsule_split_over_the_last_packet():
    """The FIN goes with the last DATA frame of a packet, not the first."""
    sessions = []
    port = next_port()
    server = await _serve(port, sessions.append)
    capsule = _frame(CLOSE_SESSION, (7).to_bytes(4, "big") + b"bye")
    try:
        async with _client(port) as c:
            c.send(2, b"\x00" + _frame(4, b""))
            await c.open_session(0)
            await _until(lambda: sessions, "the session")
            c.send(0, _frame(0, capsule[:5]) + _frame(0, capsule[5:]), fin=True)
            await _until(lambda: sessions[0].session_closed, "the close")
            event = sessions[0]._session_close_event
            assert (event.error_code, bytes(event.reason)) == (7, b"bye")
    finally:
        server.close()


# --- memory ---------------------------------------------------------------

def _rss():
    gc.collect()
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS"):
                return int(line.split()[1]) * 1024


LONG_PATH = b"/" + b"p" * 60000


async def _reset_requests(c, first, count):
    """Complete request headers without FIN, then a reset that keeps them."""
    assert c._quic.reset_stream_at_negotiated()
    request = _headers(b"GET", LONG_PATH)
    sids = [4 * i for i in range(first, first + count)]
    for sid in sids:
        c.send(sid, request)
        c._quic.reset_stream(sid, 0x10C, reliable_size=len(request))
    await _until(lambda: all(map(c._quic.stream_released, sids)), "the resets")


async def _unknown_session(c, first, count):
    """WebTransport streams that name a session the server does not have."""
    sids = [4 * i + 2 for i in range(first + 1, first + 1 + count)]
    for sid in sids:
        c.send(sid, _varint(0x54) + _varint(4000), fin=True)
    await _until(lambda: all(map(c._quic.stream_released, sids)), "the streams")


async def _ended_sessions(c, first, count):
    """Sessions with a long path, each ended by a FIN."""
    for i in range(first, first + count):
        await c.open_session(4 * i, b"/wt?" + LONG_PATH)
        c.send(4 * i, b"", fin=True)
        await _until(lambda: c._quic.stream_released(4 * i), "the session's end")


# Case: what to send, streams measured, bytes each kept when never freed.
CASES = {
    "reset-requests": (_reset_requests, 1024, 60000),
    "unknown-session": (_unknown_session, 16384, 1024),
    "ended-sessions": (_ended_sessions, 512, 60000),
}


async def _measure(case, port):
    send, count, _ = CASES[case]
    server = await _serve(port, lambda session: None)
    async with _client(port) as c:
        c.send(2, b"\x00" + _frame(4, b""))
        warmup = count // 4 // BATCH * BATCH
        for first in range(0, warmup + count, BATCH):
            if first == warmup:
                before = _rss()
            await send(c, first, BATCH)
        print(_rss() - before)
    server.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="reads /proc/self/status")
@pytest.mark.parametrize("case", CASES)
def test_an_open_connection_keeps_no_ended_stream(case):
    env = dict(os.environ)
    # Freed blocks held back by the sanitizer would count as growth.
    env["ASAN_OPTIONS"] = ":".join(
        filter(None, [env.get("ASAN_OPTIONS"), "quarantine_size_mb=1"]))
    proc = subprocess.run([sys.executable, __file__, case, str(next_port())],
                          env=env, capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-3000:]
    _, count, kept = CASES[case]
    assert int(proc.stdout.split()[-1]) < count * kept / 4


if __name__ == "__main__":
    asyncio.run(_measure(sys.argv[1], int(sys.argv[2])))
