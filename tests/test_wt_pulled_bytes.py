"""worker_prepare_to_send_pulled_bytes counts WebTransport stream bytes."""
import asyncio
import os

import pytest

from aiopquic.asyncio.webtransport import connect_webtransport, serve_webtransport
from aiopquic.quic.events import WebTransportNewStream

from ._ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
CA_FILE = os.path.join(CERTS_DIR, "test-ca.crt")
SNI = "test.example.com"
REQUEST = b"q" * 4096
REPLY = 256 * 1024

pytestmark = pytest.mark.skipif(
    not os.path.exists(CERT_FILE), reason="picoquic certs not found")


async def test_both_ends_count_their_stream_bytes():
    port = next_port()
    accepted = asyncio.get_running_loop().create_future()

    async def reply(session, sid):
        async for _ in session.receive_stream_data(sid):
            pass
        await session.send_stream_data_drained(sid, b"r" * REPLY, end_stream=True)

    async def handler(session):
        if not accepted.done():
            accepted.set_result(session)
        async for ev in session.events():
            if isinstance(ev, WebTransportNewStream):
                asyncio.get_running_loop().create_task(reply(session, ev.stream_id))

    server = await serve_webtransport("127.0.0.1", port, "/wt", handler=handler,
                                      cert_file=CERT_FILE, key_file=KEY_FILE)
    try:
        async with connect_webtransport("127.0.0.1", port, "/wt", sni=SNI,
                                        ca_file=CA_FILE) as wt:
            peer = await asyncio.wait_for(accepted, 3.0)
            sid = await wt.create_stream(bidir=True)
            wt.send_stream_data(sid, REQUEST, end_stream=True)
            got = 0
            async for part in wt.receive_stream_data(sid):
                got += len(part.data)
            assert got == REPLY
            assert wt._transport.worker_prepare_to_send_pulled_bytes >= len(REQUEST)
            assert peer._transport.worker_prepare_to_send_pulled_bytes >= REPLY
    finally:
        server.close()
