"""What a client sent about itself, read on the server: the TLS server name
and ALPN offer of a connection, the CONNECT's :authority, :path, Origin and
WT-Available-Protocols of a WebTransport session. Kept past the close,
bounded, and safe for any bytes."""
import asyncio
import os
import ssl
import sys

import pytest

from aiopquic._binding._transport import _unpack_names
from aiopquic.asyncio import connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportServerSession, connect_webtransport, serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.connection import QuicConnection
from aiopquic.quic.events import (
    ConnectionTerminated, HandshakeCompleted, StreamDataReceived,
)

from ._ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
ALPN = "raw-proto"
IDLE_TIMEOUT = 0x433

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")

_LINUX = sys.platform.startswith("linux")
WORKERS = [1, pytest.param(3, marks=pytest.mark.skipif(
    not _LINUX, reason="several workers need Linux"))]
RAW = ["serve", "dispatch"]
WT = ["serve_webtransport", "dispatch"]


def _server_cfg(alpns=(ALPN,), **kw):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=list(alpns), **kw)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg(sni=None, alpns=(ALPN,), **kw):
    return QuicConfiguration(is_client=True, alpn_protocols=list(alpns),
                             server_name=sni, verify_mode=ssl.CERT_NONE, **kw)


class _Server:
    """A server of either stack; what it saw at first contact and after."""

    def __init__(self):
        self.port = next_port()
        self.conns = []
        self.early = []         # connections, read in create_protocol
        self.terminated = []    # (connection, event)
        self.sessions = []
        self.wt_early = []      # sessions, read in their constructor
        self.handle = None

    async def start(self, kind, workers=1, cfg=None, wt_path="*",
                    wt_supported=None):
        seen = self

        class Protocol(QuicConnectionProtocol):
            def __init__(self, conn, stream_handler=None):
                super().__init__(conn, stream_handler=stream_handler)
                seen.conns.append(conn)
                seen.early.append((conn.sni, conn.offered_alpns))

            def quic_event_received(self, event):
                if isinstance(event, ConnectionTerminated):
                    seen.terminated.append((self._quic, event))

        class Session(WebTransportServerSession):
            def __init__(self, transport, state):
                super().__init__(transport, state)
                seen.wt_early.append(_wt_info(self))

        async def handler(session):
            seen.sessions.append(session)

        cfg = cfg or _server_cfg()
        if kind == "serve":
            self.handle = await serve("127.0.0.1", self.port, configuration=cfg,
                                      create_protocol=Protocol, workers=workers)
        elif kind == "dispatch":
            self.handle = await serve_dispatch(
                "127.0.0.1", self.port, configuration=cfg,
                create_protocol=Protocol, wt_path=wt_path, wt_handler=handler,
                wt_session_factory=Session,
                wt_supported_protocols=wt_supported, workers=workers)
        else:
            self.handle = await serve_webtransport(
                "127.0.0.1", self.port, wt_path, handler=handler,
                cert_file=CERT_FILE, key_file=KEY_FILE, session_factory=Session,
                wt_supported_protocols=wt_supported, configuration=cfg,
                workers=workers)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.handle.close()


def _info(conn):
    return conn.sni, conn.offered_alpns


def _wt_info(s):
    return s.sni, s.authority, s.path, s.origin, s.offered_protocols


async def _until(predicate, timeout=15.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


# --- an HTTP/3 client that sends any header bytes -------------------------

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


def _varint(v):
    return v.to_bytes(1, "big") if v < 0x40 else (v | 0x4000).to_bytes(2, "big")


def _connect_request(**fields):
    headers = [(b":method", b"CONNECT"), (b":scheme", b"https"),
               (b":protocol", b"webtransport")]
    names = {"authority": b":authority", "path": b":path", "origin": b"origin",
             "protocols": b"wt-available-protocols"}
    headers += [(names[k], v) for k, v in fields.items()]
    block = b"\0\0" + b"".join(
        _qint(len(n), 3, 0x20) + n + _qint(len(v), 7, 0) + v for n, v in headers)
    return b"\x01" + _varint(len(block)) + block


class _H3Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.replies = {}

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.replies[event.stream_id] = (
                self.replies.get(event.stream_id, b"") + bytes(event.data))

    async def request(self, **fields):
        """Send the CONNECT; return once the server answered."""
        self._quic.send_stream_data(2, b"\x00\x04\x00")     # control: SETTINGS
        self._quic.send_stream_data(0, _connect_request(**fields))
        await _until(lambda: self.replies.get(0))


def _h3(port, sni=None):
    return connect("127.0.0.1", port, configuration=_client_cfg(sni, ["h3"]),
                   create_protocol=_H3Client)


# --- raw QUIC -------------------------------------------------------------

@pytest.mark.parametrize("workers", WORKERS)
@pytest.mark.parametrize("kind", RAW)
@pytest.mark.parametrize("served", [[ALPN], ["newer", ALPN]],
                         ids=["one-alpn", "two-alpns"])
async def test_raw_values_match_and_outlive_the_connection(kind, workers, served):
    sent = ["nobody-has-this", ALPN, "nor-this"]
    async with await _Server().start(kind, workers, _server_cfg(served)) as srv:
        async with connect("127.0.0.1", srv.port, configuration=_client_cfg(
                "relay.example", sent)) as client:
            assert _info(client._quic) == (None, [])
            await _until(lambda: srv.conns)
            assert srv.early == [("relay.example", sent)]
        await _until(lambda: srv.terminated)
        conn = srv.conns[0]
        assert conn.closed
        assert _info(conn) == ("relay.example", sent)
    assert _info(conn) == ("relay.example", sent)
    conn.offered_alpns.clear()
    assert conn.offered_alpns == sent


@pytest.mark.parametrize("kind", RAW)
async def test_raw_without_sni(kind):
    # TLS carries no server name for an IP address.
    async with await _Server().start(kind) as srv:
        for name in ("first.example", None, "third.example", None):
            async with connect("127.0.0.1", srv.port,
                               configuration=_client_cfg(name)):
                pass
        await _until(lambda: len(srv.terminated) == 4)
        assert [c.sni for c in srv.conns] == [
            "first.example", None, "third.example", None]


@pytest.mark.parametrize("workers", WORKERS)
@pytest.mark.parametrize("kind", RAW)
async def test_raw_concurrent_clients_do_not_mix(kind, workers):
    n = 12
    async with await _Server().start(kind, workers) as srv:
        gate = asyncio.Event()

        async def one(i):
            async with connect("127.0.0.1", srv.port, configuration=_client_cfg(
                    f"c{i}.example", [f"only-{i}", ALPN])):
                await gate.wait()

        tasks = [asyncio.create_task(one(i)) for i in range(n)]
        await _until(lambda: len(srv.conns) == n)
        want = sorted((f"c{i}.example", [f"only-{i}", ALPN]) for i in range(n))
        assert sorted(_info(c) for c in srv.conns) == want
        if workers > 1:
            assert len({id(c._transport) for c in srv.conns}) > 1
        gate.set()
        await asyncio.gather(*tasks)
        await _until(lambda: len(srv.terminated) == n)
        assert sorted(_info(c) for c in srv.conns) == want


async def test_raw_resumed_connection_has_its_values(tmp_path):
    cfg = _client_cfg("again.example",
                      session_ticket_file=str(tmp_path / "tickets"))
    async with await _Server().start("serve") as srv:
        for n in range(1, 6):
            async with connect("127.0.0.1", srv.port, configuration=cfg) as c:
                resumed = c._quic._session_resumed(0)
                await _until(lambda: len(srv.conns) == n)
            if resumed:
                break
        assert resumed
        assert [_info(c) for c in srv.conns] == [("again.example", [ALPN])] * n


@pytest.mark.parametrize("name", [
    "t\u00ebst.\u4f8b\u3048", "a\r\nb\x1b[31m\x7f", "s" * 255],
    ids=["non-ascii", "control", "longest"])
async def test_raw_odd_server_names(name):
    async with await _Server().start("serve") as srv:
        async with connect("127.0.0.1", srv.port,
                           configuration=_client_cfg(name)):
            await _until(lambda: srv.conns)
        assert srv.conns[0].sni == name


async def test_the_transport_forgets_a_closed_connection():
    async with await _Server().start("serve") as srv:
        async with connect("127.0.0.1", srv.port,
                           configuration=_client_cfg("gone.example")):
            await _until(lambda: srv.conns)
            conn = srv.conns[0]
            transport, ptr = conn._transport, conn._cnx_ptr
            assert transport.client_hello_info(ptr) == ("gone.example", [ALPN])
        await _until(
            lambda: transport.client_hello_info(ptr) == (None, []))
        assert _info(conn) == ("gone.example", [ALPN])


async def test_values_beside_a_client_certificate():
    cfg = _server_cfg(verify_mode=ssl.CERT_REQUIRED, cafile=CA_FILE)
    async with await _Server().start("dispatch", cfg=cfg) as srv:
        client = _client_cfg("mtls.example", ["x", ALPN])
        client.load_cert_chain(CERT_FILE, KEY_FILE)
        async with connect("127.0.0.1", srv.port, configuration=client):
            await _until(lambda: srv.conns)
            conn = srv.conns[0]
            with open(CERT_FILE) as f:
                der = ssl.PEM_cert_to_DER_cert(
                    f.read().partition("-----END")[0] + "-----END CERTIFICATE-----\n")
            assert conn.peer_certificate(binary_form=True) == der
            assert _info(conn) == ("mtls.example", ["x", ALPN])


@pytest.mark.parametrize("kind", RAW)
async def test_alpn_acceptance_is_exact(kind):
    async with await _Server().start(kind) as srv:
        for offer in (["other"], [ALPN + "x"], [ALPN[:-1]], ["other", "more"]):
            with pytest.raises(ConnectionError):
                async with connect("127.0.0.1", srv.port,
                                   configuration=_client_cfg("no.example", offer)):
                    pass
        assert not srv.conns
        async with connect("127.0.0.1", srv.port, configuration=_client_cfg()):
            await _until(lambda: srv.conns)


async def test_one_alpn_with_separators_in_its_name():
    name = 'a, "b" c'
    async with await _Server().start("serve", cfg=_server_cfg([name])) as srv:
        async with connect("127.0.0.1", srv.port,
                           configuration=_client_cfg(alpns=[name])):
            await _until(lambda: srv.conns)
        assert srv.conns[0].offered_alpns == [name]


def test_unpack_names_takes_any_bytes():
    assert _unpack_names(b"") == []
    assert _unpack_names(b"\x02\x0a\x0a\x00\x03\xff\x00a") == [
        "\n\n", "", "\ufffd\0a"]
    # A length past the end never reads past it.
    assert _unpack_names(b"\x05ab") == ["ab"]


# --- WebTransport ---------------------------------------------------------

@pytest.mark.parametrize("workers", WORKERS)
@pytest.mark.parametrize("kind", WT)
async def test_wt_values_match_and_outlive_the_session(kind, workers):
    async with await _Server().start(kind, workers, wt_path="/relay",
                                     wt_supported=["v2", "v1"]) as srv:
        async with connect_webtransport(
                "127.0.0.1", srv.port, "/relay?room=7", sni="wt.example",
                wt_available_protocols=["v3", "v2", "v1"],
                configuration=_client_cfg()) as client:
            assert _wt_info(client) == (None, None, None, None, [])
            await _until(lambda: srv.sessions)
            want = ("wt.example", "wt.example", "/relay?room=7", None,
                    ["v3", "v2", "v1"])
            assert srv.wt_early == [want]
        session = srv.sessions[0]
        await _until(lambda: session.session_closed)
        assert _wt_info(session) == want
        assert session.negotiated_protocol == "v2"
    assert _wt_info(session) == want


@pytest.mark.parametrize("workers", WORKERS)
@pytest.mark.parametrize("kind", WT)
async def test_wt_concurrent_clients_do_not_mix(kind, workers):
    n = 12
    async with await _Server().start(kind, workers) as srv:
        gate = asyncio.Event()

        async def one(i):
            async with _h3(srv.port, f"s{i}.example") as c:
                await c.request(authority=b"a%d" % i, path=b"/p%d" % i,
                                origin=b"https://o%d" % i,
                                protocols=b'"q%d"' % i)
                await gate.wait()

        tasks = [asyncio.create_task(one(i)) for i in range(n)]
        await _until(lambda: len(srv.sessions) == n)
        want = sorted((f"s{i}.example", f"a{i}", f"/p{i}", f"https://o{i}",
                       [f"q{i}"]) for i in range(n))
        assert sorted(_wt_info(s) for s in srv.sessions) == want
        if workers > 1:
            assert len({id(s._transport) for s in srv.sessions}) > 1
        gate.set()
        await asyncio.gather(*tasks)
        await _until(lambda: all(s.session_closed for s in srv.sessions))
        assert sorted(_wt_info(s) for s in srv.sessions) == want


@pytest.mark.parametrize("kind", WT)
async def test_wt_absent_and_empty_fields(kind):
    async with await _Server().start(kind) as srv:
        async with _h3(srv.port) as c:
            await c.request(path=b"/")
        async with _h3(srv.port) as c:
            await c.request(authority=b"", path=b"/", origin=b"", protocols=b"")
        await _until(lambda: len(srv.sessions) == 2)
        assert [_wt_info(s) for s in srv.sessions] == [
            (None, None, "/", None, []), (None, "", "/", "", [])]


async def _wt_one(**fields):
    """The session a CONNECT with these header bytes opens."""
    async with await _Server().start("serve_webtransport") as srv:
        async with _h3(srv.port, "odd.example") as c:
            await c.request(**fields)
            await _until(lambda: srv.sessions)
        return srv.sessions[0]


async def test_wt_values_are_cut_at_their_limits():
    s = await _wt_one(authority=b"a" * 512, path=b"/" + b"p" * 1023,
                      origin=b"o" * 512)
    assert (s.authority, s.path, s.origin) == ("a" * 512, "/" + "p" * 1023,
                                               "o" * 512)
    s = await _wt_one(authority=b"a" * 513, path=b"/" + b"p" * 3000,
                      origin=b"o" * 2000)
    assert (s.authority, s.path, s.origin) == ("a" * 512, "/" + "p" * 1023,
                                               "o" * 512)
    # A character the limit splits.
    s = await _wt_one(authority="\u00e9".encode() * 300, path=b"/",
                      origin=b"o" + "\u00e9".encode() * 300)
    assert s.authority == "\u00e9" * 256
    assert s.origin == "o" + "\u00e9" * 255 + "\ufffd"


async def test_wt_odd_bytes():
    every = bytes(range(256))
    s = await _wt_one(authority=b"a\0b", path=b"/" + every,
                      origin=b"\xff\xfe\r\nset-cookie: x",
                      protocols=b'"\xff\0", "ok"')
    assert s.sni == "odd.example"
    assert s.authority == "a\0b"
    assert s.path == "/" + every.decode("utf-8", "replace")
    assert s.origin == "\ufffd\ufffd\r\nset-cookie: x"
    assert s.offered_protocols == ["\ufffd\0", "ok"]


@pytest.mark.parametrize("sent, names", [
    (b'"a", b ,"c";v=1,"", ,', ["a", "b", "c"]),
    (b'"' + b"n" * 300 + b'", "z"', ["n" * 255, "z"]),
    # 101 bytes a name with its length: ten fit, and none after the first
    # that does not.
    (b",".join([b"m" * 100] * 11 + [b"s"]), ["m" * 100] * 10),
    (b",".join([b"m" * 255] * 4 + [b"s"]), ["m" * 255] * 4),
    (b"," * 3000, []),
    (b'"', ['"']),
], ids=["forms", "long-name", "long-list", "full-list", "commas", "quote"])
async def test_wt_offered_protocol_lists(sent, names):
    s = await _wt_one(path=b"/", protocols=sent)
    assert s.offered_protocols == names


# --- a client that vanishes -----------------------------------------------

async def _vanish(port, alpns, sni, streams=()):
    """Connect, send, and stop without a close."""
    conn = QuicConnection(configuration=_client_cfg(sni, alpns, idle_timeout=2.0))
    conn.connect(("127.0.0.1", port))
    done = False
    async with asyncio.timeout(10):
        while not done:
            conn._drain_and_convert()
            while (event := conn.next_event()) is not None:
                done = done or isinstance(event, HandshakeCompleted)
            await asyncio.sleep(0.01)
    for sid, data in streams:
        conn.send_stream_data(sid, data)
    await asyncio.sleep(0.3)
    conn.stop()


@pytest.mark.parametrize("kind", RAW)
async def test_raw_values_after_the_client_vanished(kind):
    cfg = _server_cfg(idle_timeout=2.0)
    async with await _Server().start(kind, cfg=cfg) as srv:
        await _vanish(srv.port, ["x", ALPN], "lost.example")
        await _until(lambda: srv.terminated)
        assert srv.terminated[0][1].local_error == IDLE_TIMEOUT
        assert _info(srv.conns[0]) == ("lost.example", ["x", ALPN])


@pytest.mark.parametrize("kind", WT)
async def test_wt_values_after_the_client_vanished(kind):
    cfg = _server_cfg(idle_timeout=2.0)
    async with await _Server().start(kind, cfg=cfg) as srv:
        await _vanish(srv.port, ["h3"], "lost.example", [
            (2, b"\x00\x04\x00"),
            (0, _connect_request(authority=b"a", path=b"/lost", origin=b"o",
                                 protocols=b"p"))])
        await _until(lambda: srv.sessions and srv.sessions[0].session_closed)
        assert (srv.sessions[0]._session_close_event.local_error
                == IDLE_TIMEOUT)
        assert _wt_info(srv.sessions[0]) == (
            "lost.example", "a", "/lost", "o", ["p"])


# --- ClientHello bytes only another stack sends ---------------------------

class _Bytes(str):
    """A str that encodes to the bytes it was made from."""

    def __new__(cls, raw):
        self = super().__new__(cls, raw.decode("latin-1"))
        self.raw = raw
        return self

    def encode(self, *args):
        return self.raw


@pytest.mark.parametrize("sni, want", [
    (b"n" * 256, "n" * 255),
    (b"n" * 900, "n" * 255),
    ("\u00e9".encode() * 200, "\u00e9" * 127 + "\ufffd"),
    (b"\xff\xfe.example", "\ufffd\ufffd.example"),
], ids=["256", "900", "split", "invalid"])
async def test_client_hello_bytes_from_aioquic(sni, want):
    pytest.importorskip("aioquic")
    from aioquic.asyncio import connect as aio_connect
    from aioquic.quic.configuration import QuicConfiguration as AioConfiguration

    offer = [b"\x0a\x0a", b"\xff\0", b"g" * 255, ALPN.encode()]
    offer += [b"%03d" % i + b"f" * 97 for i in range(10)]
    async with await _Server().start("dispatch") as srv:
        cfg = AioConfiguration(is_client=True, verify_mode=ssl.CERT_NONE,
                               alpn_protocols=[_Bytes(a) for a in offer],
                               server_name=_Bytes(sni))
        async with aio_connect("127.0.0.1", srv.port, configuration=cfg):
            await _until(lambda: srv.conns)
        assert srv.conns[0].sni == want
        # 3 + 3 + 256 + 10 bytes, then 101 a name: seven more fit in 1024.
        assert srv.conns[0].offered_alpns == [
            a.decode("utf-8", "replace") for a in offer[:11]]
