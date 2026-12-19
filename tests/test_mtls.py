"""Mutual TLS: a server asks clients for a certificate, checks it against
its client CA and reports the verified identity, over raw QUIC,
WebTransport and the single-port dispatch of both.

Certificates: picoquic's mtls_ed25519 set (CN=quic-client, signed by
quic-ca), plus CAs, chains and leaves made with openssl in a temporary
folder.
"""
import asyncio
import os
import shutil
import ssl
import subprocess
import sys
import time
import types

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio import _workers
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.dispatch import serve_dispatch
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportError, connect_webtransport, serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import HandshakeCompleted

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
MTLS = (MTLS_CERT, MTLS_KEY)
ALPN = "hq-interop"
WT_PATH = "/wt"

# TLS alerts as QUIC CRYPTO_ERROR (0x100 + alert).
CERTIFICATE_EXPIRED = 0x12d
CERTIFICATE_UNKNOWN = 0x12e
UNKNOWN_CA = 0x130
CERTIFICATE_REQUIRED = 0x174

LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="SO_REUSEPORT load balancing is Linux-only")

pytestmark = [
    pytest.mark.skipif(not os.path.exists(MTLS_CERT),
                       reason="picoquic mTLS certs not found"),
]


# -- certificates -----------------------------------------------------------

EXT_CA = ("basicConstraints=critical,CA:TRUE\n"
          "keyUsage=critical,keyCertSign,cRLSign\n"
          "subjectKeyIdentifier=hash\n")

# An attribute type OID longer than 80 characters, named for openssl only.
LONG_OID = "1.3.6.1.4.1." + ".".join(str(10**9 + i) for i in range(9))

KEYS = {
    "ec": ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"],
    "ed25519": ["-newkey", "ed25519"],
    "rsa2048": ["-newkey", "rsa:2048"],
    "rsa4096": ["-newkey", "rsa:4096"],
}


def _leaf_ext(eku="clientAuth", san=None):
    ext = "basicConstraints=CA:FALSE\n"
    if eku:
        ext += f"extendedKeyUsage={eku}\n"
    if san:
        ext += f"subjectAltName={san}\n"
    return ext


class Pki:
    """openssl in a folder: CAs, intermediates and leaves."""

    def __init__(self, d):
        self.d = d
        self.n = 0

    def _path(self, name):
        return os.path.join(self.d, name)

    def _write(self, name, text):
        with open(self._path(name), "w") as f:
            f.write(text)
        return self._path(name)

    def _openssl(self, *args):
        subprocess.run(["openssl", *args], cwd=self.d, check=True,
                       capture_output=True)

    def _req_cnf(self, ext=""):
        self.n += 1
        return self._write(f"req{self.n}.cnf", (
            f"oid_section=oids\n[oids]\nlongattr={LONG_OID}\n"
            "[req]\ndistinguished_name=dn\n[dn]\n[ext]\n" + ext))

    def self_signed(self, name, subject, ext, key="ec"):
        self._openssl("req", "-x509", "-config", self._req_cnf(ext),
                      "-extensions", "ext", "-nodes", "-days", "3650",
                      "-subj", subject, *KEYS[key], "-keyout", f"{name}.key",
                      "-out", f"{name}.crt")
        return self._path(f"{name}.crt"), self._path(f"{name}.key")

    def root(self, name):
        return self.self_signed(name, f"/CN={name}", EXT_CA)

    def issue(self, name, issuer, subject=None, ext=None, key="ec",
              dates=None, serial=None, utf8=False):
        """A certificate for `name` signed by `issuer` (a name)."""
        self._openssl("req", "-new", "-config", self._req_cnf(), "-nodes",
                      *(["-utf8"] if utf8 else []),
                      "-subj", subject or f"/CN={name}", *KEYS[key],
                      "-keyout", f"{name}.key", "-out", f"{name}.csr")
        extfile = self._write(f"{name}.ext", ext or _leaf_ext())
        if dates:
            self._write(f"{name}.idx", "")
            self._write(f"{name}.ser", "1000\n")
            cnf = self._write(f"{name}.ca.cnf", (
                "[ca]\ndefault_ca=c\n[c]\n"
                f"database=./{name}.idx\nnew_certs_dir=.\n"
                f"serial=./{name}.ser\ndefault_md=sha256\npolicy=p\n"
                "unique_subject=no\n[p]\ncommonName=supplied\n"))
            self._openssl("ca", "-config", cnf, "-batch", "-notext",
                          "-cert", f"{issuer}.crt", "-keyfile", f"{issuer}.key",
                          "-in", f"{name}.csr", "-out", f"{name}.crt",
                          "-startdate", dates[0], "-enddate", dates[1],
                          "-extfile", extfile)
        else:
            self._openssl("x509", "-req", "-in", f"{name}.csr",
                          "-CA", f"{issuer}.crt", "-CAkey", f"{issuer}.key",
                          *(["-set_serial", serial] if serial
                            else ["-CAcreateserial"]),
                          "-days", "365", "-extfile", extfile,
                          "-out", f"{name}.crt")
        return self._path(f"{name}.crt"), self._path(f"{name}.key")

    def bundle(self, name, *paths):
        text = ""
        for path in paths:
            with open(path) as f:
                text += f.read()
        return self._write(name, text)


def _der_len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _der_len(len(body)) + body


def _oid(dotted):
    parts = [int(x) for x in dotted.split(".")]
    out = bytes([40 * parts[0] + parts[1]])
    for v in parts[2:]:
        chunk = [v & 0x7F]
        v >>= 7
        while v:
            chunk.append(0x80 | (v & 0x7F))
            v >>= 7
        out += bytes(reversed(chunk))
    return _tlv(0x06, out)


def _hostile_sans():
    """GeneralNames, raw: a DNS name with an embedded NUL, a UTF-8 DNS
    name, a DNS name that is not UTF-8, a DirName and a registered ID."""
    cn = _tlv(0x31, _tlv(0x30, _oid("2.5.4.3") + _tlv(0x0C, b"dir-name")))
    org = _tlv(0x31, _tlv(0x30, _oid("2.5.4.10") + _tlv(0x0C, b"Dir Org")))
    names = (_tlv(0x82, b"good.example\x00.evil.example")
             + _tlv(0x82, "bücher.example".encode())
             + _tlv(0x82, b"raw\xff.example")
             + _tlv(0xA4, _tlv(0x30, org + cn))
             + _tlv(0x88, _oid("1.2.3.4")[2:]))
    return _tlv(0x30, names).hex()


class Certs:
    """Trusted roots quic-ca and ca2 (ca2 -> ica -> ica2), an untrusted root
    ca3, and client leaves of every kind the tests need."""

    def __init__(self, d):
        p = Pki(d)
        p.root("ca2")
        p.root("ca3")
        p.issue("ica", "ca2", ext=EXT_CA)
        p.issue("ica2", "ica", ext=EXT_CA)
        self.alice = p.issue(
            "alice", "ca2", "/C=US/O=Example Org/CN=alice",
            _leaf_ext(san="DNS:alice.example.com,IP:192.0.2.1,"
                          "IP:2001:db8::1,URI:spiffe://example.org/node/alice,"
                          "email:alice@example.com"))
        self.bob = p.issue("bob", "ca2")
        self.ed25519 = p.issue("ed", "ca2", key="ed25519")
        self.rsa = p.issue("rsa", "ca2", key="rsa2048")
        carol, carol_key = p.issue("carol", "ica")
        self.carol = carol
        self.carol_chain = (p.bundle("carol-chain.pem", carol,
                                     p._path("ica.crt")), carol_key)
        self.carol_bare = (carol, carol_key)
        sans = ",".join(f"DNS:host{i}.big.example.com" for i in range(150))
        big, big_key = p.issue("big", "ica2", key="rsa4096",
                               ext=_leaf_ext(san=sans))
        self.big = big
        self.big_chain = (p.bundle("big-chain.pem", big, p._path("ica2.crt"),
                                   p._path("ica.crt")), big_key)
        self.mallory = p.issue("mallory", "ca3")
        self.expired = p.issue("expired", "ca2",
                               dates=("20200101000000Z", "20210101000000Z"))
        self.future = p.issue("future", "ca2",
                              dates=("20400101000000Z", "20410101000000Z"))
        self.server_eku = p.issue("srv", "ca2", ext=_leaf_ext("serverAuth"))
        self.self_signed = p.self_signed("selfie", "/CN=selfie", _leaf_ext())
        self.pinned = p.self_signed("pinned", "/CN=pinned", _leaf_ext())
        self.zoe = p.issue("zoe", "ca2", "/O=Ørg Ünïcode/CN=Zoë",
                           serial="0x7F1E2D3C4B5A69788796A5B4C3D2E1F00112233",
                           utf8=True)
        self.hostile = p.issue("hostile", "ca2",
                               ext=_leaf_ext(san="DER:" + _hostile_sans()))
        literal = _tlv(0x30, _tlv(0x82, b"raw\\xff.example")).hex()
        self.literal = p.issue("literal", "ca2",
                               ext=_leaf_ext(san="DER:" + literal))
        self.zero_serial = p.issue("zero", "ca2", serial="0")
        self.oddname = p.issue("oddname", "ca2",
                               "/longattr=long attribute name/CN=oddname")
        self.long_serial = p.issue(
            "serial20", "ca2", serial="0x7F" + "A5" * 19)
        issuer = "ca2"
        for i in range(17):
            p.issue(f"deep{i}", issuer, ext=EXT_CA)
            issuer = f"deep{i}"
        deep, deep_key = p.issue("deepleaf", issuer)
        self.deep_chain = (p.bundle("deep-chain.pem", deep, *(
            p._path(f"deep{i}.crt") for i in reversed(range(17)))), deep_key)
        self.combined = p.bundle("alice-combined.pem", *self.alice)
        self.server_combined = p.bundle("server-combined.pem", CERT_FILE,
                                        KEY_FILE)
        self.ica_only = p._path("ica.crt")
        self.bundle = p.bundle("client-ca.pem", MTLS_CA, p._path("ca2.crt"))
        self.pinned_store = self.pinned[0]
        self.dir = d


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if shutil.which("openssl") is None:
        pytest.skip("openssl command not found")
    version = subprocess.run(["openssl", "version"], capture_output=True,
                             text=True).stdout
    if not version.startswith("OpenSSL 3"):
        pytest.skip(f"needs the OpenSSL 3 command, found {version.strip()}")
    return Certs(str(tmp_path_factory.mktemp("mtls")))


def _der(path):
    """DER of the first certificate in a PEM file."""
    with open(path) as f:
        text = f.read()
    end = "-----END CERTIFICATE-----"
    return ssl.PEM_cert_to_DER_cert(text[:text.index(end) + len(end)])


def _cn(cert):
    for rdn in cert["subject"]:
        for key, value in rdn:
            if key == "commonName":
                return value
    return None


def _check_identity(cert, der, leaf):
    """The reported identity is exactly `leaf`, and the dict matches
    ssl.getpeercert()'s decoding of it."""
    assert der == _der(leaf)
    expected = ssl._ssl._test_decode_cert(leaf)
    for key in ("subject", "issuer", "version", "serialNumber", "notBefore",
                "notAfter"):
        assert cert[key] == expected[key], key
    assert cert.get("subjectAltName") == expected.get("subjectAltName")


# -- servers and clients ----------------------------------------------------

def _server_cfg(mode=None, cafile=None, **kw):
    kw.setdefault("is_client", False)
    cfg = QuicConfiguration(alpn_protocols=[ALPN], verify_mode=mode,
                            cafile=cafile, **kw)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    return cfg


def _client_cfg(pair=None, **kw):
    cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                            verify_mode=ssl.CERT_NONE, **kw)
    if pair is not None:
        cfg.load_cert_chain(*pair)
    return cfg


class Server:
    """A server of one stack that records, per peer address, the identity
    the app sees when it first meets the connection, and any stream data
    it is given."""

    def __init__(self, stack, cfg, workers=1, port=None):
        self.stack, self.cfg, self.workers = stack, cfg, workers
        self.port = port or next_port()
        self.seen = {}
        self.data = []

    def _record(self, peer, conn):
        self.seen[peer] = (conn.peer_certificate(),
                           conn.peer_certificate(binary_form=True),
                           id(conn.transport))

    def _protocol(self, conn, stream_handler=None):
        self._record(conn.peer_address(), conn)
        server = self

        class Recording(QuicConnectionProtocol):
            def quic_event_received(self, event):
                if hasattr(event, "data") and getattr(event, "data"):
                    server.data.append(bytes(event.data))

        return Recording(conn, stream_handler=stream_handler)

    def _handler(self, session):
        self._record(session.peer_address(), session)

    @property
    def transports(self):
        return self.server.transports

    def live(self):
        return sum(t.counters["live_cnxs"] for t in self.transports)

    async def until_idle(self):
        async with asyncio.timeout(10):
            while self.live():
                await asyncio.sleep(0.02)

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


def _server(stack, cfg, workers=1, port=None):
    return Server("dispatch" if stack.startswith("dispatch") else stack,
                  cfg, workers, port)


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


# -- required mode ----------------------------------------------------------

@pytest.mark.parametrize("stack", STACKS)
async def test_required_reports_the_client_identity(stack):
    cfg = _server_cfg(ssl.CERT_REQUIRED, MTLS_CA)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect(MTLS, wt=_over_wt(stack))
        assert _cn(cert) == "quic-client"
        _check_identity(cert, der, MTLS_CERT)


@pytest.mark.parametrize("kind", ["ed25519", "ecdsa", "rsa"])
@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_key_types(stack, kind, certs):
    pair = {"ed25519": certs.ed25519, "ecdsa": certs.bob,
            "rsa": certs.rsa}[kind]
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        cert, der, _ = await server.connect(pair)
        _check_identity(cert, der, pair[0])


@pytest.mark.parametrize("stack", STACKS)
async def test_client_sends_its_chain(stack, certs):
    """root (in the store) -> intermediate -> leaf, the client sending
    leaf and intermediate; the identity is the leaf."""
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        cert, der, _ = await server.connect(certs.carol_chain,
                                            wt=_over_wt(stack))
        assert _cn(cert) == "carol"
        _check_identity(cert, der, certs.carol)


@pytest.mark.parametrize("stack", STACKS)
async def test_large_identity_and_three_certificate_chain(stack, certs):
    """An RSA-4096 leaf with 150 names, sent with two intermediates."""
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        cert, der, _ = await server.connect(certs.big_chain,
                                            wt=_over_wt(stack))
        assert len(der) > 4000
        assert len(cert["subjectAltName"]) == 150
        _check_identity(cert, der, certs.big)


@pytest.mark.parametrize("stack", STACKS)
async def test_pinned_self_signed_peer(stack, certs):
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.pinned_store)) as server:
        cert, der, _ = await server.connect(certs.pinned, wt=_over_wt(stack))
        _check_identity(cert, der, certs.pinned[0])
        await _refused(server, stack, certs.self_signed, CERTIFICATE_UNKNOWN)


@pytest.mark.parametrize("stack", STACKS)
async def test_each_connection_reports_its_own_identity(stack, certs):
    """Two roots in one CA file; concurrent clients of both."""
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server(stack, cfg) as server:
        pairs = [certs.alice, certs.bob, MTLS, certs.rsa] * 6
        got = await asyncio.gather(*(
            server.connect(p, wt=_over_wt(stack)) for p in pairs))
        assert [_cn(c) for c, _, _ in got] == [
            "alice", "bob", "quic-client", "rsa"] * 6
        assert [d for _, d, _ in got] == [_der(p[0]) for p in pairs]


REFUSALS = {
    "no-certificate": (None, CERTIFICATE_REQUIRED),
    "untrusted-ca": ("mallory", UNKNOWN_CA),
    "self-signed": ("self_signed", CERTIFICATE_UNKNOWN),
    "expired": ("expired", CERTIFICATE_EXPIRED),
    "not-yet-valid": ("future", CERTIFICATE_EXPIRED),
    "server-auth-only": ("server_eku", CERTIFICATE_UNKNOWN),
    "missing-intermediate": ("carol_bare", UNKNOWN_CA),
}


@pytest.mark.parametrize("case", list(REFUSALS))
@pytest.mark.parametrize("stack", STACKS)
async def test_required_refuses(stack, case, certs):
    """Refused with the alert's code, promptly; the app never sees the
    connection or session, and the next good client is the only one."""
    attr, code = REFUSALS[case]
    pair = getattr(certs, attr) if attr else None
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        await _refused(server, stack, pair, code)
        assert not server.seen
        await server.connect(certs.alice, wt=_over_wt(stack))
        assert len(server.seen) == 1
        assert not server.data


@pytest.mark.parametrize("case", ["no-certificate", "untrusted-ca"])
@pytest.mark.parametrize("stack", ["raw", "dispatch-raw"])
async def test_refused_client_data_never_reaches_the_app(stack, case, certs):
    """A client that writes before its handshake is confirmed gets nothing
    to the server app."""
    attr, code = REFUSALS[case]
    pair = getattr(certs, attr) if attr else None
    async with _server(stack, _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        start = time.monotonic()
        with pytest.raises(ConnectionError) as info:
            async with connect("127.0.0.1", server.port,
                               configuration=_client_cfg(pair),
                               wait_connected=False) as c:
                for sid in (0, 4, 8):
                    c._quic.send_stream_data(sid, b"secret" * 100,
                                             end_stream=True)
                await c.wait_connected()
        assert time.monotonic() - start < 3
        assert f"error_code={code})" in str(info.value)
        assert not server.seen and not server.data


@pytest.mark.parametrize("stack", STACKS)
async def test_server_reads_verify_mode_whatever_is_client_says(stack, certs):
    """A configuration that never set is_client (it defaults to True) still
    asks clients for a certificate when given to a server."""
    cfg = QuicConfiguration(alpn_protocols=[ALPN], cafile=certs.bundle,
                            verify_mode=ssl.CERT_REQUIRED)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    assert cfg.is_client
    async with _server(stack, cfg) as server:
        await _refused(server, stack, None, CERTIFICATE_REQUIRED)
        cert, der, _ = await server.connect(certs.alice, wt=_over_wt(stack))
        _check_identity(cert, der, certs.alice[0])
        assert len(server.seen) == 1


@pytest.mark.parametrize("stack", STACKS)
async def test_duck_typed_configuration_with_is_client_set(stack, certs):
    """A configuration object that is not a QuicConfiguration, with
    is_client=True: servers still read verify_mode as client auth."""
    real = QuicConfiguration(alpn_protocols=[ALPN], cafile=certs.bundle,
                             verify_mode=ssl.CERT_REQUIRED)
    real.load_cert_chain(CERT_FILE, KEY_FILE)
    cfg = types.SimpleNamespace(**vars(real))
    assert cfg.is_client
    async with _server(stack, cfg) as server:
        await _refused(server, stack, None, CERTIFICATE_REQUIRED)
        cert, der, _ = await server.connect(certs.alice, wt=_over_wt(stack))
        _check_identity(cert, der, certs.alice[0])
    no_ca = types.SimpleNamespace(**vars(real))
    no_ca.cafile = None
    await _serve_raises(ValueError, no_ca)


@pytest.mark.parametrize("stack", STACKS)
async def test_server_from_a_default_configuration(stack, certs):
    """A configuration left at is_client=True serves on every entry point,
    without client auth."""
    cfg = QuicConfiguration(alpn_protocols=[ALPN])
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect(certs.alice, wt=_over_wt(stack))
        assert cert is None and der is None


# -- optional mode ----------------------------------------------------------

@pytest.mark.parametrize("stack", STACKS)
async def test_optional_admits_a_client_without_certificate(stack, certs):
    cfg = _server_cfg(ssl.CERT_OPTIONAL, certs.bundle)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect(None, wt=_over_wt(stack))
        assert cert is None and der is None
        cert, der, _ = await server.connect(MTLS, wt=_over_wt(stack))
        _check_identity(cert, der, MTLS_CERT)


@pytest.mark.parametrize("case", ["untrusted-ca", "self-signed", "expired",
                                  "not-yet-valid", "server-auth-only",
                                  "missing-intermediate"])
@pytest.mark.parametrize("stack", STACKS)
async def test_optional_never_downgrades_a_bad_certificate(stack, case, certs):
    attr, code = REFUSALS[case]
    cfg = _server_cfg(ssl.CERT_OPTIONAL, certs.bundle)
    async with _server(stack, cfg) as server:
        await _refused(server, stack, getattr(certs, attr), code)
        assert not server.seen


@pytest.mark.parametrize("stack", STACKS)
async def test_default_server_reports_no_identity(stack, certs):
    """No verification, no identity, even when the client sends one."""
    async with _server(stack, _server_cfg()) as server:
        for pair in (MTLS, certs.mallory, certs.expired):
            cert, der, _ = await server.connect(pair, wt=_over_wt(stack))
            assert cert is None and der is None


# -- resumption and 0-RTT ---------------------------------------------------

class _Client(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.handshake = None

    def quic_event_received(self, event):
        if isinstance(event, HandshakeCompleted):
            self.handshake = event


async def _handshake(port, cfg):
    async with connect("127.0.0.1", port, configuration=cfg,
                       create_protocol=_Client) as c:
        return c.handshake


async def test_tickets_do_not_bypass_client_auth(tmp_path, monkeypatch, certs):
    """A ticket from a server without client auth, on the same port with the
    same ticket key, neither resumes nor carries 0-RTT data past an mTLS
    server; nor does a ticket from the mTLS server itself."""
    key = os.urandom(32)
    monkeypatch.setattr(_workers.SharedPort, "start_args",
                        lambda self, worker: {"ticket_key": key})
    tickets = str(tmp_path / "tickets.bin")
    port = next_port()
    async with _server("raw", _server_cfg(), port=port):
        for _ in range(5):
            hs = await _handshake(port, _client_cfg(session_ticket_file=tickets))
            if hs.session_resumed:
                break
        else:
            pytest.fail("the ticket never resumed on the plain server")

    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server("raw", cfg, port=port) as server:
        with pytest.raises(ConnectionError) as info:
            async with connect("127.0.0.1", port, wait_connected=False,
                               configuration=_client_cfg(
                                   session_ticket_file=tickets)) as c:
                c._quic.send_stream_data(0, b"early" * 100, end_stream=True)
                await c.wait_connected()
        assert f"error_code={CERTIFICATE_REQUIRED})" in str(info.value)
        assert not server.seen and not server.data
        for _ in range(3):
            hs = await _handshake(port, _client_cfg(
                certs.alice, session_ticket_file=tickets))
            assert not hs.session_resumed and not hs.early_data_accepted
        assert len(server.seen) == 3
        assert all(_cn(c) == "alice" for c, _, _ in server.seen.values())
        with pytest.raises(ConnectionError):
            await _handshake(port, _client_cfg(session_ticket_file=tickets))
        assert len(server.seen) == 3 and not server.data


# -- identity isolation and slot reuse ---------------------------------------

@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_a_reused_slot_never_reports_an_old_identity(stack, certs):
    """Optional mode: each closed connection's slot goes to the next one;
    an anonymous client after an identified one reports None."""
    cfg = _server_cfg(ssl.CERT_OPTIONAL, certs.bundle)
    async with _server(stack, cfg) as server:
        for pair in (certs.alice, None, certs.bob, None, MTLS, None) * 3:
            cert, der, _ = await server.connect(pair)
            if pair is None:
                assert cert is None and der is None
            else:
                _check_identity(cert, der, pair[0])
            await server.until_idle()


@LINUX_ONLY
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
        await server.until_idle()


@LINUX_ONLY
@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_four_workers_optional_slot_reuse(stack, certs):
    cfg = _server_cfg(ssl.CERT_OPTIONAL, certs.bundle)
    async with _server(stack, cfg, workers=4) as server:
        for _ in range(3):
            pairs = [certs.alice, None, certs.bob, None] * 8
            got = await asyncio.gather(*(server.connect(p) for p in pairs))
            assert [c and _cn(c) for c, _, _ in got] == [
                "alice", None, "bob", None] * 8
            await server.until_idle()


@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_churn_frees_every_certificate(stack, certs):
    """Accepted and refused connections in bulk; every slot and its DER is
    freed (the sanitizer job checks for leaks)."""
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server(stack, cfg) as server:
        mix = [certs.alice, None, certs.big_chain, certs.mallory,
               certs.bob, certs.expired]
        for _ in range(4):
            results = await asyncio.gather(
                *(server.connect(p) for p in mix * 4), return_exceptions=True)
            for pair, result in zip(mix * 4, results):
                if pair in (certs.alice, certs.bob, certs.big_chain):
                    assert not isinstance(result, BaseException), result
                else:
                    assert isinstance(result, ConnectionError), result
        await server.until_idle()


# -- certificate dict --------------------------------------------------------

async def test_certificate_dict_matches_getpeercert(certs):
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server("raw", cfg) as server:
        alice, der, _ = await server.connect(certs.alice)
        _check_identity(alice, der, certs.alice[0])
        zoe, der, _ = await server.connect(certs.zoe)
        _check_identity(zoe, der, certs.zoe[0])
    assert alice["subjectAltName"] == (
        ("DNS", "alice.example.com"), ("IP Address", "192.0.2.1"),
        ("IP Address", "2001:DB8:0:0:0:0:0:1"),
        ("URI", "spiffe://example.org/node/alice"),
        ("email", "alice@example.com"))
    assert alice["subject"] == ((("countryName", "US"),),
                                (("organizationName", "Example Org"),),
                                (("commonName", "alice"),))
    assert zoe["subject"] == ((("organizationName", "Ørg Ünïcode"),),
                              (("commonName", "Zoë"),))
    assert len(zoe["serialNumber"]) >= 38
    assert "subjectAltName" not in zoe
    assert alice["notAfter"].endswith(" GMT")


async def test_hostile_certificate_contents(certs):
    """Embedded NUL, UTF-8 and non-UTF-8 DNS names, a DirName and a
    registered ID; an attribute OID longer than 80 characters; a 20-octet
    serial. Distinct names stay distinct; what getpeercert() can decode
    matches it."""
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server("raw", cfg) as server:
        hostile, der, _ = await server.connect(certs.hostile)
        assert der == _der(certs.hostile[0])
        odd, der, _ = await server.connect(certs.oddname)
        _check_identity(odd, der, certs.oddname[0])
        serial, der, _ = await server.connect(certs.long_serial)
        _check_identity(serial, der, certs.long_serial[0])
        literal, der, _ = await server.connect(certs.literal)
        _check_identity(literal, der, certs.literal[0])
        zero, der, _ = await server.connect(certs.zero_serial)
        _check_identity(zero, der, certs.zero_serial[0])
    assert hostile["subjectAltName"] == (
        ("DNS", "good.example\x00.evil.example"),
        ("DNS", "bücher.example"),
        ("DNS", b"raw\xff.example"),
        ("DirName", ((("organizationName", "Dir Org"),),
                     (("commonName", "dir-name"),))),
        ("Registered ID", "1.2.3.4"),
    )
    # Raw bytes and the same text written out never compare equal.
    assert literal["subjectAltName"] == (("DNS", "raw\\xff.example"),)
    assert hostile["subjectAltName"][2][1] != literal["subjectAltName"][0][1]
    assert zero["serialNumber"] == "00"
    assert odd["subject"][0] == ((LONG_OID, "long attribute name"),)
    assert len(LONG_OID) > 80
    assert serial["serialNumber"] == "7F" + "A5" * 19


@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_key_read_from_the_certificate_file(stack, certs):
    """load_cert_chain(certfile) with no keyfile reads the key from
    certfile, as ssl does, on the client and on the server."""
    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                            verify_mode=ssl.CERT_REQUIRED, cafile=certs.bundle)
    cfg.load_cert_chain(certs.server_combined)
    async with _server(stack, cfg) as server:
        cert, der, _ = await server.connect((certs.combined,))
        _check_identity(cert, der, certs.alice[0])
        with pytest.raises(ssl.SSLError):
            await server.connect((certs.alice[0],))
        assert len(server.seen) == 1


@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_more_certificates_than_picotls_takes_fail_closed(stack, certs):
    """A valid 19-certificate chain (leaf, 17 intermediates, trusted root)."""
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.bundle)
    async with _server(stack, cfg) as server:
        with pytest.raises(ConnectionError) as info:
            await server.connect(certs.deep_chain)
        assert "error_code=" in str(info.value)
        assert not server.seen


@pytest.mark.parametrize("stack", ["raw", "wt"])
async def test_intermediate_alone_in_the_ca_file_fails_closed(stack, certs):
    """No partial chains: an intermediate in cafile is no trust anchor."""
    cfg = _server_cfg(ssl.CERT_REQUIRED, certs.ica_only)
    async with _server(stack, cfg) as server:
        await _refused(server, stack, certs.carol_chain, UNKNOWN_CA)
        await _refused(server, stack, certs.carol_bare, UNKNOWN_CA)
        assert not server.seen


async def test_a_server_transport_with_client_auth_cannot_dial():
    t = TransportContext()
    try:
        t.start(is_client=False, cert_file=CERT_FILE, key_file=KEY_FILE,
                client_auth=2, ca_file=MTLS_CA)
        with pytest.raises(RuntimeError):
            t.create_client_connection("127.0.0.1", 4433, sni="x", alpn=ALPN)
    finally:
        t.stop()


async def test_connect_webtransport_verifies_with_a_server_side_config():
    """A configuration with is_client=False still makes
    connect_webtransport check the server's certificate."""
    port = next_port()
    server = await serve_webtransport(
        "127.0.0.1", port, WT_PATH, handler=lambda s: None,
        cert_file=CERT_FILE, key_file=KEY_FILE)
    try:
        cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
        assert cfg.verify_peer
        with pytest.raises(WebTransportError):
            async with connect_webtransport("127.0.0.1", port, WT_PATH,
                                            sni="test.example.com", timeout=3,
                                            configuration=cfg):
                pass
        cfg.cafile = os.path.join(CERTS_DIR, "test-ca.crt")
        async with connect_webtransport("127.0.0.1", port, WT_PATH,
                                        sni="test.example.com", timeout=3,
                                        configuration=cfg) as wt:
            assert wt.session_ready
    finally:
        server.close()


# -- configuration errors -----------------------------------------------------

def test_verify_mode_needs_a_client_ca():
    for mode in (ssl.CERT_OPTIONAL, ssl.CERT_REQUIRED):
        with pytest.raises(ValueError):
            QuicConfiguration(is_client=False, verify_mode=mode)
    cfg = QuicConfiguration(is_client=False, verify_mode=ssl.CERT_NONE)
    assert not cfg.verify_peer
    assert QuicConfiguration(is_client=False).verify_peer
    cfg = QuicConfiguration(is_client=False, verify_mode=ssl.CERT_REQUIRED,
                            cafile=MTLS_CA)
    assert cfg.verify_peer
    assert QuicConfiguration(is_client=True).verify_peer


async def _serve_raises(exc, cfg):
    with pytest.raises(exc):
        await serve("127.0.0.1", next_port(), configuration=cfg)
    with pytest.raises(exc):
        await serve_webtransport("127.0.0.1", next_port(), WT_PATH,
                                 handler=lambda s: None, cert_file=CERT_FILE,
                                 key_file=KEY_FILE, configuration=cfg)
    with pytest.raises(exc):
        await serve_dispatch("127.0.0.1", next_port(), configuration=cfg,
                             wt_path=WT_PATH, wt_handler=lambda s: None)


async def test_config_errors_raise_before_the_network_thread(tmp_path):
    threads = len(os.listdir("/proc/self/task")) if os.path.isdir(
        "/proc/self/task") else None
    cfg = _server_cfg()
    cfg.verify_mode = ssl.CERT_REQUIRED
    await _serve_raises(ValueError, cfg)
    for mode in (ssl.CERT_OPTIONAL, ssl.CERT_REQUIRED):
        await _serve_raises(ValueError, _server_cfg(mode, is_client=True))
    cfg.cafile = str(tmp_path / "missing.pem")
    await _serve_raises(OSError, cfg)
    empty = tmp_path / "empty.pem"
    empty.write_text("")
    cfg.cafile = str(empty)
    await _serve_raises(ssl.SSLError, cfg)
    keyless = _server_cfg()
    keyless.load_cert_chain(CERT_FILE)
    with pytest.raises(ssl.SSLError):
        await serve("127.0.0.1", next_port(), configuration=keyless)
    with pytest.raises(ssl.SSLError):
        await serve_dispatch("127.0.0.1", next_port(), configuration=keyless,
                             wt_path=WT_PATH, wt_handler=lambda s: None)
    with pytest.raises(ssl.SSLError):
        await serve_webtransport("127.0.0.1", next_port(), WT_PATH,
                                 handler=lambda s: None, cert_file=CERT_FILE,
                                 key_file=CERT_FILE)
    if threads is not None:
        assert len(os.listdir("/proc/self/task")) == threads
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


async def test_unreadable_ca_file_raises(tmp_path):
    ca = tmp_path / "ca.pem"
    shutil.copy(MTLS_CA, ca)
    ca.chmod(0)
    if os.access(ca, os.R_OK):
        pytest.skip("running with permission to read any file")
    await _serve_raises(OSError, _server_cfg(ssl.CERT_REQUIRED, str(ca)))


# -- another TLS stack ------------------------------------------------------

async def test_aioquic_client_certificates(certs):
    """aioquic as the client: accepted with its identity; without a
    certificate or with an untrusted one, closed with the alert's code and
    never seen by the app. aioquic reports its handshake complete before
    the server's verdict, so the refusal arrives as the connection's close.
    (aioquic has no public way to ask a client for a certificate, so the
    other direction is not tested.)"""
    aio = pytest.importorskip("aioquic.asyncio")
    aio_cfg = pytest.importorskip("aioquic.quic.configuration")

    def cfg(pair):
        c = aio_cfg.QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                      verify_mode=ssl.CERT_NONE)
        if pair:
            c.load_cert_chain(*pair)
        return c

    async with _server("raw", _server_cfg(ssl.CERT_REQUIRED,
                                          certs.bundle)) as server:
        for pair, leaf in ((certs.alice, certs.alice[0]),
                           (certs.rsa, certs.rsa[0]),
                           (certs.carol_chain, certs.carol)):
            server.seen.clear()
            async with asyncio.timeout(5):
                async with aio.connect("127.0.0.1", server.port,
                                       configuration=cfg(pair)) as c:
                    port = c._transport.get_extra_info("sockname")[1]
                    cert, der, _ = await server._lookup(("127.0.0.1", port))
            _check_identity(cert, der, leaf)
        server.seen.clear()
        for pair, code in ((None, CERTIFICATE_REQUIRED),
                           (certs.mallory, UNKNOWN_CA)):
            start = time.monotonic()
            async with asyncio.timeout(5):
                async with aio.connect("127.0.0.1", server.port,
                                       configuration=cfg(pair)) as c:
                    await c.wait_closed()
                    assert c._quic._close_event.error_code == code
            assert time.monotonic() - start < 3
        assert not server.seen
        # Proof of possession: alice's certificate, signed with bob's key.
        serialization = pytest.importorskip(
            "cryptography.hazmat.primitives.serialization")
        stolen = cfg(certs.alice)
        with open(certs.bob[1], "rb") as f:
            stolen.private_key = serialization.load_pem_private_key(f.read(),
                                                                    None)
        async with asyncio.timeout(5):
            async with aio.connect("127.0.0.1", server.port,
                                   configuration=stolen) as c:
                await c.wait_closed()
                assert 0x100 <= c._quic._close_event.error_code < 0x200
        # All 19 certificates sent.
        async with asyncio.timeout(5):
            async with aio.connect("127.0.0.1", server.port,
                                   configuration=cfg(certs.deep_chain)) as c:
                await c.wait_closed()
                assert 0x100 <= c._quic._close_event.error_code < 0x200
        assert not server.seen
