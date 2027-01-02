"""A send_stream_data_drained() waiting on a full TX event ring returns
when its connection or session closes, also when the engine has stopped."""
import asyncio
import logging
import os

import pytest

from aiopquic._binding._transport import TransportContext
from aiopquic.asyncio.protocol import QuicConnectionProtocol
from aiopquic.asyncio.client import connect
from aiopquic.asyncio.server import serve
from aiopquic.asyncio.webtransport import (
    WebTransportSession, connect_webtransport, serve_webtransport)
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.connection import _EVT_CLOSE, QuicConnection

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

needs_certs = pytest.mark.skipif(not os.path.exists(CA_FILE),
                                 reason="picoquic certs not found")
# 0.9 waits before the send; 1.0 sends into the full ring and waits on
# its BufferError.
waits = pytest.mark.parametrize("hard_wait_at", [0.9, 1.0],
                                ids=["before-send", "after-send"])


def fill(transport):
    try:
        while True:
            transport._tx_push_unwoken()
    except BufferError:
        pass


def park(conn, transport, sid, hard_wait_at):
    """A write waiting on the ring event. Runs without yielding to the
    loop, so a wake the worker sends meanwhile is not delivered."""
    for _ in range(1000):
        fill(transport)
        task = asyncio.Task(
            conn.send_stream_data_drained(
                sid, b"x", soft_yield_at=2, hard_wait_at=hard_wait_at),
            loop=asyncio.get_running_loop(), eager_start=True)
        if not task.done():
            return task
    pytest.fail("the write never found the ring full")


async def returns(task):
    done, _ = await asyncio.wait({task}, timeout=2)
    if not done:
        task.cancel()
        pytest.fail("writer still parked after the close")
    assert task.result() is None


# No worker drains this transport: only the close can wake the writer.

@waits
@pytest.mark.parametrize("how", ["client event", "server event", "engine stop"])
async def test_raw_close_wakes_the_writer(how, hard_wait_at):
    transport = TransportContext(tx_ring_cap=4)
    conn = QuicConnection(configuration=QuicConfiguration())
    conn._transport = transport
    conn.send_stream_data(0, b"x")
    writer = park(conn, transport, 0, hard_wait_at)
    if how == "client event":
        conn._handle_raw_event(_EVT_CLOSE, 0, None, 0, 0, 0, 0, 0)
    elif how == "server event":
        conn._enqueue_raw(_EVT_CLOSE, 0, None, 0, 0, 0)
    else:
        transport.stop()
        conn._engine_closed()
    await returns(writer)


def wt_session(transport):
    s = WebTransportSession(transport, "client")
    s._loop = asyncio.get_running_loop()
    s._session_ready = s._loop.create_future()
    s._session_ready.set_result(None)
    return s


@pytest.mark.parametrize("by", ["us", "peer"])
async def test_wt_close_wakes_the_writer(by):
    transport = TransportContext(tx_ring_cap=4)
    s = wt_session(transport)
    writer = park(s, transport, 0, 0.9)
    if by == "us":
        s.close()
    else:
        s._on_session_closed(0, None)
    await returns(writer)


@needs_certs
@waits
async def test_raw_server_stop_wakes_the_writer(hard_wait_at):
    port = next_port()
    conns = []

    def protocol(conn, stream_handler=None):
        conns.append(conn)
        return QuicConnectionProtocol(conn, stream_handler=stream_handler)

    cfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN],
                            event_ring_capacity=16)
    cfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=cfg,
                         create_protocol=protocol)
    try:
        ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                                 server_name=SNI, cafile=CA_FILE)
        async with connect("127.0.0.1", port, configuration=ccfg):
            while not conns:
                await asyncio.sleep(0.01)
            conn = conns[0]
            sid = conn.get_next_available_stream_id(is_unidirectional=True)
            await conn.send_stream_data_drained(sid, b"x")
            writer = park(conn, conn._transport, sid, hard_wait_at)
            server.close()
            await returns(writer)
    finally:
        server.close()


@needs_certs
@waits
async def test_wt_close_and_server_stop_wake_the_writer(hard_wait_at):
    port = next_port()
    sessions = asyncio.Queue()

    async def handler(session):
        sessions.put_nowait(session)
        await session.wait_closed()

    server = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=handler,
        cert_file=CERT_FILE, key_file=KEY_FILE,
        configuration=QuicConfiguration(is_client=False,
                                        event_ring_capacity=16))
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE):
            session = await asyncio.wait_for(sessions.get(), 5)
            sid = await session.create_stream(bidir=False)
            writer = park(session, session._transport, sid, hard_wait_at)
            session.close()
            server.close()
            await returns(writer)
    finally:
        server.close()


async def test_other_closes_do_not_use_up_a_queued_close(caplog):
    """Sessions of one transport share the ring event: a close that waits
    for room outlasts the wakes of the closes after it."""
    transport = TransportContext(tx_ring_cap=4)
    fill(transport)
    first = wt_session(transport)
    with caplog.at_level(logging.WARNING):
        first.close()
        retries = asyncio.all_tasks() - {asyncio.current_task()}
        assert retries
        for _ in range(5):
            await asyncio.sleep(0.01)
            wt_session(transport).close()
        await asyncio.sleep(0.01)
    try:
        assert not any(t.done() for t in retries)
        assert "TX ring stayed full" not in caplog.text
    finally:
        mine = asyncio.all_tasks() - {asyncio.current_task()}
        for t in mine:
            t.cancel()
        await asyncio.gather(*mine, return_exceptions=True)
