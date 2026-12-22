"""Both drained-send implementations leave no waiter behind on any exit."""
import asyncio
from types import SimpleNamespace

import pytest

from aiopquic.asyncio.webtransport import WebTransportSession
from aiopquic.exceptions import StreamRingFull
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.connection import QuicConnection


class ObservedEvent(asyncio.Event):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Queue()
        self.waiters = set()

    async def wait(self):
        task = asyncio.current_task()
        self.waiters.add(task)
        self.started.put_nowait(task)
        try:
            return await super().wait()
        finally:
            self.waiters.remove(task)


def sender(kind):
    transport = SimpleNamespace(tx_event_ring_drain_event=ObservedEvent(),
                                set_tx_data_drain_need=lambda sc, need: None)
    if kind == 'raw':
        s = QuicConnection(configuration=QuicConfiguration())
        s._transport = transport
        s._stream_ctxs[2] = 123  # Existing stream; no native allocation in this test.
    else:
        s = WebTransportSession(transport, 'client', SimpleNamespace())
    s._stream_tx_drain_events[2] = ObservedEvent()
    s.tx_event_ring_fill = lambda: 0
    return s


@pytest.mark.parametrize('kind', ['raw', 'wt'])
@pytest.mark.parametrize('full', ['stream', 'ring'])
@pytest.mark.parametrize('outcome', ['cancel', 'drain', 'close'])
async def test_send_leaves_no_waiter_on_every_exit(kind, full, outcome,
                                                   monkeypatch):
    # The fake sc has no TX ring to read.
    monkeypatch.setattr('aiopquic.quic.connection.stream_ctx_get_tx',
                        lambda sc: 0)
    s = sender(kind)
    attempts = []

    def send(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            raise StreamRingFull('full') if full == 'stream' else BufferError('full')

    s.send_stream_data = send
    stream_event = s._stream_tx_drain_events[2]
    ring_event = s._transport.tx_event_ring_drain_event
    armed, other = ((stream_event, ring_event) if full == 'stream'
                    else (ring_event, stream_event))
    task = asyncio.create_task(s.send_stream_data_drained(2, b'payload'))
    wait = await asyncio.wait_for(armed.started.get(), 1)
    assert wait is task, 'the writer awaits the event itself, in no child task'
    assert other.started.empty()
    if outcome == 'cancel':
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(attempts) == 1
    else:
        if outcome == 'close':
            if kind == 'raw':
                s._closed = True
            else:
                s._session_closed.set()
        armed.set()
        await asyncio.wait_for(task, 1)
        assert len(attempts) == (1 if outcome == 'close' else 2)
    assert not stream_event.waiters
    assert not ring_event.waiters
