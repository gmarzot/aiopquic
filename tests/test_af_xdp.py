"""use_af_xdp asks a server's network thread for picoquic's AF_XDP copy-mode
TX. Where AF_XDP can't open (no privileges, no usable interface) or can't
take a datagram (loopback), it goes out by sendmsg; data flows either way."""
import asyncio
import os
import ssl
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
