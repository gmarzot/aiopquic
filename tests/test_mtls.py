"""Mutual TLS: a server asks clients for a certificate, checks it against
its client CA and reports the verified identity, over raw QUIC,
WebTransport and the single-port dispatch of both.

Certificates: picoquic's mtls_ed25519 set (CN=quic-client, signed by
quic-ca), plus CAs and leaves made with openssl in a temporary folder.
"""
import asyncio
import os
import shutil
import ssl
import subprocess
import sys
import time

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportError, connect_webtransport, serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
MTLS_DIR = os.path.join(CERTS_DIR, "mtls_ed25519")
MTLS_CA = os.path.join(MTLS_DIR, "ca.crt")
MTLS_CERT = os.path.join(MTLS_DIR, "client.crt")
MTLS_KEY = os.path.join(MTLS_DIR, "client.key")
ALPN = "hq-interop"
WT_PATH = "/wt"

# TLS alerts as QUIC CRYPTO_ERROR (0x100 + alert).
CERTIFICATE_REQUIRED = 0x174
UNKNOWN_CA = 0x130

pytestmark = [
    pytest.mark.skipif(not os.path.exists(MTLS_CERT),
                       reason="picoquic mTLS certs not found"),
]


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True,
                   capture_output=True)


def _make_ca(d, name):
    _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:P-256", "-nodes", "-days", "3650",
             "-subj", f"/CN={name}", "-keyout", f"{name}.key",
             "-out", f"{name}.crt",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=d)


def _make_leaf(d, ca, name, subject, san=None):
    _openssl("req", "-new", "-newkey", "ec", "-pkeyopt",
             "ec_paramgen_curve:P-256", "-nodes", "-subj", subject,
             "-keyout", f"{name}.key", "-out", f"{name}.csr", cwd=d)
    ext = "basicConstraints=CA:FALSE\nextendedKeyUsage=clientAuth\n"
    if san:
        ext += f"subjectAltName={san}\n"
    with open(os.path.join(d, f"{name}.ext"), "w") as f:
        f.write(ext)
    _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.crt",
             "-CAkey", f"{ca}.key", "-CAcreateserial", "-days", "365",
             "-extfile", f"{name}.ext", "-out", f"{name}.crt", cwd=d)
    return os.path.join(d, f"{name}.crt"), os.path.join(d, f"{name}.key")


class Certs:
    """A second CA trusted beside quic-ca, two client leaves from it, and a
    leaf from a CA the server does not trust."""

    def __init__(self, d):
        _make_ca(d, "ca2")
        _make_ca(d, "ca3")
        self.alice = _make_leaf(
            d, "ca2", "alice", "/C=US/O=Example Org/CN=alice",
            "DNS:alice.example.com,IP:192.0.2.1,IP:2001:db8::1,"
            "URI:spiffe://example.org/node/alice")
        self.bob = _make_leaf(d, "ca2", "bob", "/CN=bob")
        self.mallory = _make_leaf(d, "ca3", "mallory", "/CN=mallory")
        self.bundle = os.path.join(d, "client-ca.pem")
        with open(self.bundle, "w") as out:
            for path in (MTLS_CA, os.path.join(d, "ca2.crt")):
                with open(path) as f:
                    out.write(f.read())


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl command not found")
    return Certs(str(tmp_path_factory.mktemp("mtls")))


def _der(path):
    with open(path) as f:
        return ssl.PEM_cert_to_DER_cert(f.read())


def _cn(cert):
    for rdn in cert["subject"]:
        for key, value in rdn:
            if key == "commonName":
                return value
    return None


def _server_cfg(mode=None, cafile=None):
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                            verify_mode=mode, cafile=cafile)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg(pair=None):
    cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                            verify_mode=ssl.CERT_NONE)
    if pair is not None:
        cfg.load_cert_chain(*pair)
    return cfg


class Server:
    """A server of one stack that records, per peer address, the identity
    the app sees when it first meets the connection."""

    def __init__(self, stack, cfg, workers=1):
        self.stack, self.cfg, self.workers = stack, cfg, workers
        self.port = next_port()
        self.seen = {}

    def _record(self, peer, conn):
        self.seen[peer] = (conn.peer_certificate(),
                           conn.peer_certificate(binary_form=True),
                           id(conn.transport))

    def _protocol(self, conn, stream_handler=None):
        self._record(conn.peer_address(), conn)
        return QuicConnectionProtocol(conn, stream_handler=stream_handler)

    def _handler(self, session):
        self._record(session.peer_address(), session)

    async def __aenter__(self):
        if self.stack == "raw":
            self.server = await serve(
                "127.0.0.1", self.port, configuration=self.cfg,
                create_protocol=self._protocol, workers=self.workers)
        elif self.stack == "wt":
            self.server = await serve_webtransport(
                "127.0.0.1", self.port, WT_PATH, handler=self._handler,
                cert_file=CERT_FILE, key_file=KEY_FILE,
                configuration=self.cfg, workers=self.workers)
        else:
            self.server = await serve_dispatch(
                "127.0.0.1", self.port, configuration=self.cfg,
                create_protocol=self._protocol, wt_path=WT_PATH,
                wt_handler=self._handler, workers=self.workers)
        return self

    async def __aexit__(self, *exc):
        self.server.close()

    async def connect(self, pair=None, wt=None):
        """Connect a client presenting `pair`; return what the server app
        recorded for it. A refused client raises ConnectionError."""
        if wt is None:
            wt = self.stack == "wt"
        cfg = _client_cfg(pair)
        if wt:
            async with connect_webtransport(
                    "127.0.0.1", self.port, WT_PATH, configuration=cfg,
                    timeout=5) as session:
                return await self._lookup(session.local_address())
        async with connect("127.0.0.1", self.port, configuration=cfg) as c:
            return await self._lookup(c._quic.local_address())

    async def _lookup(self, local):
        async with asyncio.timeout(5):
            while local not in self.seen:
                await asyncio.sleep(0.01)
        return self.seen[local]


STACKS = ["raw", "wt", "dispatch-raw", "dispatch-wt"]


def _server(stack, cfg, workers=1):
    return Server("dispatch" if stack.startswith("dispatch") else stack,
                  cfg, workers)


def _over_wt(stack):
    return stack in ("wt", "dispatch-wt")


async def _refused(server, stack, pair, code):
    """The client is refused with `code`, promptly."""
    start = time.monotonic()
    with pytest.raises(ConnectionError) as info:
        await server.connect(pair, wt=_over_wt(stack))
    assert time.monotonic() - start < 3, "refusal waited for a timeout"
    if _over_wt(stack):
        assert isinstance(info.value, WebTransportError)
    assert f"error_code={code})" in str(info.value), str(info.value)


@pytest.mark.parametrize("stack", STACKS)
async def test_required_reports_the_client_identity(stack):
    cfg = _server_cfg(ssl.CERT_REQUIRED, MTLS_CA)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect((MTLS_CERT, MTLS_KEY),
                                            wt=_over_wt(stack))
        assert _cn(cert) == "quic-client"
        assert der == _der(MTLS_CERT)


@pytest.mark.parametrize("stack", STACKS)
async def test_each_connection_reports_its_own_identity(stack, certs):
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server(stack, cfg) as server:
        pairs = [certs.alice, certs.bob, (MTLS_CERT, MTLS_KEY)] * 2
        got = await asyncio.gather(*(
            server.connect(p, wt=_over_wt(stack)) for p in pairs))
        assert [_cn(c) for c, _, _ in got] == [
            "alice", "bob", "quic-client"] * 2
        assert [d for _, d, _ in got] == [_der(p[0]) for p in pairs]


@pytest.mark.parametrize("stack", STACKS)
async def test_required_refuses_a_client_without_certificate(stack):
    cfg = _server_cfg(ssl.CERT_REQUIRED, MTLS_CA)
    async with _server(stack, cfg) as server:
        await _refused(server, stack, None, CERTIFICATE_REQUIRED)
        await server.connect((MTLS_CERT, MTLS_KEY), wt=_over_wt(stack))
        assert len(server.seen) == 1


@pytest.mark.parametrize("stack", STACKS)
async def test_required_refuses_another_ca(stack, certs):
    cfg = _server_cfg(ssl.CERT_REQUIRED, MTLS_CA)
    async with _server(stack, cfg) as server:
        await _refused(server, stack, certs.alice, UNKNOWN_CA)
        await server.connect((MTLS_CERT, MTLS_KEY), wt=_over_wt(stack))
        assert len(server.seen) == 1


@pytest.mark.parametrize("stack", STACKS)
async def test_optional(stack, certs):
    cfg = _server_cfg(ssl.CERT_OPTIONAL, MTLS_CA)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect(None, wt=_over_wt(stack))
        assert cert is None and der is None
        cert, _, _ = await server.connect((MTLS_CERT, MTLS_KEY),
                                          wt=_over_wt(stack))
        assert _cn(cert) == "quic-client"
        await _refused(server, stack, certs.mallory, UNKNOWN_CA)


@pytest.mark.parametrize("stack", STACKS)
async def test_default_server_ignores_client_certificates(stack):
    async with _server(stack, _server_cfg()) as server:
        cert, der, _ = await server.connect((MTLS_CERT, MTLS_KEY),
                                            wt=_over_wt(stack))
        assert cert is None and der is None


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="SO_REUSEPORT load balancing is Linux-only")
@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_four_workers(stack, certs):
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server(stack, cfg, workers=4) as server:
        pairs = [certs.alice, certs.bob] * 16
        got = await asyncio.gather(*(server.connect(p) for p in pairs))
        assert [_cn(c) for c, _, _ in got] == ["alice", "bob"] * 16
        assert len({w for _, _, w in got}) == 4
        results = await asyncio.gather(
            *(server.connect(None) for _ in range(16)),
            *(server.connect(certs.mallory) for _ in range(16)),
            return_exceptions=True)
        assert all(isinstance(r, ConnectionError) for r in results), results
        assert len(server.seen) == 32
        # Every connection's slot, and the certificate it held, is freed.
        transports = server.server.transports
        async with asyncio.timeout(10):
            while sum(t.counters["live_cnxs"] for t in transports):
                await asyncio.sleep(0.05)


def test_verify_mode_needs_a_client_ca():
    for mode in (ssl.CERT_OPTIONAL, ssl.CERT_REQUIRED):
        with pytest.raises(ValueError):
            QuicConfiguration(is_client=False, verify_mode=mode)
    cfg = QuicConfiguration(is_client=False, verify_mode=ssl.CERT_NONE)
    assert not cfg.verify_peer
    cfg = QuicConfiguration(is_client=False, verify_mode=ssl.CERT_REQUIRED,
                            cafile=MTLS_CA)
    assert cfg.verify_peer
    assert QuicConfiguration(is_client=True).verify_peer


async def test_config_errors_raise_before_the_network_thread(tmp_path):
    cfg = _server_cfg()
    cfg.verify_mode = ssl.CERT_REQUIRED
    with pytest.raises(ValueError):
        await serve("127.0.0.1", next_port(), configuration=cfg)
    with pytest.raises(ValueError):
        await serve_webtransport("127.0.0.1", next_port(), WT_PATH,
                                 handler=lambda s: None, cert_file=CERT_FILE,
                                 key_file=KEY_FILE, configuration=cfg)
    empty = tmp_path / "empty.pem"
    empty.write_text("")
    cfg.cafile = str(empty)
    with pytest.raises(ssl.SSLError):
        await serve("127.0.0.1", next_port(), configuration=cfg)
    with pytest.raises(NotImplementedError):
        _client_cfg().load_cert_chain(MTLS_CERT, MTLS_KEY, password="x")
    mismatched = (MTLS_CERT, os.path.join(MTLS_DIR, "server.key"))
    with pytest.raises(ssl.SSLError):
        async with connect("127.0.0.1", next_port(),
                           configuration=_client_cfg(mismatched)):
            pass
    with pytest.raises(ssl.SSLError):
        async with connect_webtransport("127.0.0.1", next_port(), WT_PATH,
                                        configuration=_client_cfg(mismatched)):
            pass
    t = TransportContext()
    try:
        with pytest.raises(ValueError):
            t.start(is_client=False, cert_file=CERT_FILE, key_file=KEY_FILE,
                    client_auth=3, ca_file=MTLS_CA)
        assert t.eventfd >= 0
    finally:
        t.stop()


async def test_certificate_dict_matches_getpeercert(certs):
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server("raw", cfg) as server:
        cert, _, _ = await server.connect(certs.alice)
    expected = ssl._ssl._test_decode_cert(certs.alice[0])
    assert cert["subjectAltName"] == (
        ("DNS", "alice.example.com"), ("IP Address", "192.0.2.1"),
        ("IP Address", "2001:DB8:0:0:0:0:0:1"),
        ("URI", "spiffe://example.org/node/alice"))
    for key in ("subject", "issuer", "version", "serialNumber", "notBefore",
                "notAfter", "subjectAltName"):
        assert cert[key] == expected[key], key
    assert cert["subject"] == ((("countryName", "US"),),
                               (("organizationName", "Example Org"),),
                               (("commonName", "alice"),))
