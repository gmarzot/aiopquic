"""WebTransportSession.events() ends with the session's close, after every
event queued before it, whatever its consumer is doing when that comes."""
import asyncio

import pytest

from aiopquic.quic.events import (
    WebTransportDatagramReceived, WebTransportNewStream,
    WebTransportSessionClosed)
from tests.test_stream_create_cancellation import session


def queue(s, *events):
    for ev in events:
        s._event_queue.put_nowait(ev)


def close(s, by):
    if by == "us":
        s.close(7, b"bye")
    else:
        s._on_session_closed(7, memoryview(b"bye"))


def check_close(ev):
    assert isinstance(ev, WebTransportSessionClosed)
    assert (ev.error_code, bytes(ev.reason)) == (7, b"bye")


by_either = pytest.mark.parametrize("by", ["us", "peer"])


@by_either
async def test_a_consumer_busy_at_the_close_gets_the_queued_events(by):
    s = session()
    first, second = (WebTransportNewStream(stream_id=i) for i in (4, 8))
    queue(s, first, second)
    got = []

    async def consume():
        async for ev in s.events():
            got.append(ev)
            if ev is first:
                close(s, by)

    await asyncio.wait_for(consume(), 1)
    assert got[:2] == [first, second]
    check_close(got[2])
    assert len(got) == 3


@by_either
async def test_a_waiting_consumer_ends_with_the_close(by):
    s = session()

    async def consume():
        return [ev async for ev in s.events()]

    task = asyncio.create_task(consume())
    await asyncio.sleep(0)
    close(s, by)
    got = await asyncio.wait_for(task, 1)
    assert len(got) == 1
    check_close(got[0])


@by_either
async def test_a_consumer_that_starts_after_the_close(by):
    s = session()
    close(s, by)
    got = [ev async for ev in s.events()]
    assert len(got) == 1
    check_close(got[0])
    # Nothing is left to wait for.
    async with asyncio.timeout(1):
        assert [ev async for ev in s.events()] == []


async def test_nothing_follows_the_close():
    s = session()
    close(s, "us")
    queue(s, WebTransportDatagramReceived(data=memoryview(b"late")))
    got = [ev async for ev in s.events()]
    assert len(got) == 1
    check_close(got[0])
