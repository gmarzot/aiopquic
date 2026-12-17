"""The bytes a RESET_STREAM_AT guarantees reach the application before its
reset, also when the reset arrives first.
"""
import asyncio
import random
from contextlib import asynccontextmanager

import pytest

from aiopquic.asyncio.webtransport import (
    WebTransportNewStream, WebTransportStreamReset, connect_webtransport,
    serve_webtransport,
)
from aiopquic.quic.configuration import QuicConfiguration

try:
    from . import test_reset_stream_credit as credit
    from ._ports import next_port
except ImportError:
    import test_reset_stream_credit as credit
    from _ports import next_port

pytestmark = credit.pytestmark

PARTS = [b"a" * 50, b"b" * 50, b"c" * 50]
CODE = credit.CODE
_until = credit._until


class Recorder(credit.Recorder):
    """Also keeps what was read before each reset, and counts the resets."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.before, self.signalled = {}, []

    def quic_event_received(self, event):
        super().quic_event_received(event)
        if isinstance(event, credit.StreamReset):
            self.signalled.append(event.stream_id)
            self.before.setdefault(event.stream_id,
                                   self.data.get(event.stream_id, b""))


async def _reset_before_data(qlog_dir, uni, reliable):
    """Streams of PARTS, all lost, then reset keeping `reliable` bytes."""
    async with credit._pair(qlog_dir) as p:
        assert await _until(p.quic.reset_stream_at_negotiated)
        p.link.to_server = False
        sids = [p.quic.get_next_available_stream_id(is_unidirectional=uni)
                for _ in range(credit.LIMIT)]
        # Each part in a frame of its own.
        for n, part in enumerate(PARTS, 1):
            for s in sids:
                p.quic.send_stream_data(s, part)
            assert await p.sent(sids, n * len(part))
        await p.quiet()
        p.link.to_server = True
        for s in sids:
            p.quic.reset_stream(s, CODE, reliable_size=reliable)
        assert await _until(lambda: all(s in p.server.resets for s in sids))
        await p.round_trip()
        return sids, p.server


@pytest.mark.asyncio
@pytest.mark.parametrize("uni", [True, False], ids=["uni", "bidi"])
@pytest.mark.parametrize("reliable", [50, 100, 70], ids=["one", "several", "partway"])
async def test_reliable_bytes_come_before_the_reset(tmp_path, monkeypatch,
                                                    uni, reliable):
    monkeypatch.setattr(credit, "Recorder", Recorder)
    whole = b"".join(PARTS)
    early = 0
    for attempt in range(10):
        qlog_dir = tmp_path / str(attempt)
        qlog_dir.mkdir()
        sids, server = await _reset_before_data(qlog_dir, uni, reliable)
        for s in sids:
            read = server.before[s]
            assert len(read) >= reliable and whole.startswith(read), read
        assert sorted(server.signalled) == sorted(sids)
        # A probe can carry the data ahead of the resets.
        early = credit._early_resets(qlog_dir, True, sids)
        if early > credit.LIMIT // 2:
            break
    assert early > credit.LIMIT // 2, "the resets never came first"


OBJECTS = [bytes([n]) * 1000 for n in range(30)]
KEPT = 20 * 1000
STREAMS = 4


class LossyLink(credit.Link):
    """5 ms each way; loses one in eight of the client's datagrams."""
    lossy = False

    def __init__(self, server_port):
        super().__init__(server_port)
        self.random = random.Random(1)

    def datagram_received(self, data, addr):
        if (self.lossy and addr[1] != self.server[1]
                and self.random.random() < 0.125):
            return
        asyncio.get_running_loop().call_later(
            0.005, super().datagram_received, data, addr)


@asynccontextmanager
async def _raw(qlog_dir):
    async with credit._pair(qlog_dir) as p:
        async def create():
            return p.quic.get_next_available_stream_id(is_unidirectional=True)
        yield p.quic, p.server, p.link, create


class WTRecorder:
    def __init__(self):
        self.before, self.signalled, self.tasks = {}, [], []

    def accept(self, session):
        self.tasks.append(asyncio.ensure_future(self._accept(session)))

    async def _accept(self, session):
        async for ev in session.events():
            if isinstance(ev, WebTransportNewStream):
                self.tasks.append(asyncio.ensure_future(
                    self._read(session, ev.stream_id)))

    async def _read(self, session, sid):
        data = b""
        async for ev in session.receive_stream_data(sid):
            if isinstance(ev, WebTransportStreamReset):
                self.before[sid] = data
                self.signalled.append(sid)
            else:
                data += bytes(ev.data)


@asynccontextmanager
async def _wt(qlog_dir):
    port, server = next_port(), WTRecorder()
    listener = await serve_webtransport(
        "127.0.0.1", port, "/wt", handler=server.accept,
        cert_file=credit.CERT_FILE, key_file=credit.KEY_FILE,
        configuration=QuicConfiguration(is_client=False,
                                        qlog_dir=str(qlog_dir)))
    transport, link = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: LossyLink(port), local_addr=("127.0.0.1", 0))
    try:
        async with connect_webtransport(
                "127.0.0.1", transport.get_extra_info("sockname")[1], "/wt",
                sni=credit.SNI, ca_file=credit.CA_FILE,
                configuration=QuicConfiguration(is_client=True)) as wt:
            yield wt, server, link, lambda: wt.create_stream(bidir=False)
    finally:
        for t in server.tasks:
            t.cancel()
        listener.close()
        transport.close()


def _resets_ahead_of_data(qlog_dir):
    """Streams whose first reset came before all the bytes it guarantees."""
    parts, resets = {}, {}
    for fr in credit._frames(qlog_dir, "quic:packet_received"):
        sid = fr.get("stream_id")
        if fr["frame_type"] == "stream":
            start = int(fr["offset"])
            parts.setdefault(sid, []).append(
                (start, start + int(fr["raw"]["length"])))
        elif fr["frame_type"] == "reset_stream_at" and sid not in resets:
            read = 0
            for a, b in sorted(parts.get(sid, [])):
                if a > read:
                    break
                read = max(read, b)
            resets[sid] = read < int(fr["reliable_size"])
    return sum(resets.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("pair", [_raw, _wt], ids=["quic", "webtransport"])
async def test_many_reliable_objects_survive_loss(tmp_path, monkeypatch, pair):
    """Losses before and after the last object kept, with later objects
    already on the way."""
    monkeypatch.setattr(credit, "Recorder", Recorder)
    monkeypatch.setattr(credit, "Link", LossyLink)
    whole = b"".join(OBJECTS)
    sent = []
    async with pair(tmp_path) as (conn, server, link, create):
        assert await _until(conn.reset_stream_at_negotiated)
        link.lossy = True
        for _ in range(10):
            sids = [await create() for _ in range(STREAMS)]
            for obj in OBJECTS:
                for s in sids:
                    conn.send_stream_data(s, obj)
            for s in sids:
                assert await _until(
                    lambda: conn.tx_sent_bytes(s) > KEPT + 1000, 20)
                conn.reset_stream(s, CODE, reliable_size=KEPT)
            assert await _until(
                lambda: all(s in server.before for s in sids), 20)
            sent += sids
        link.lossy = False
        await asyncio.sleep(0.1)
    for s in sent:
        read = server.before[s]
        assert len(read) >= KEPT and whole.startswith(read), len(read)
    assert sorted(server.signalled) == sorted(sent)
    assert _resets_ahead_of_data(tmp_path) >= STREAMS
