"""Tests for TransportContext lifecycle (picoquic + network thread)."""

import time
import pytest
from aiopquic._binding._transport import TransportContext


class TestTransportLifecycle:
    """Test start/stop of the picoquic network thread."""

    def test_start_stop_client(self):
        """Start as a client (no certs) and cleanly stop."""
        ctx = TransportContext()
        assert not ctx.started

        ctx.start(alpn="h3")
        assert ctx.started

        # Wait briefly for the network thread to become ready
        for _ in range(100):
            if ctx.thread_ready:
                break
            time.sleep(0.01)
        assert ctx.thread_ready

        ctx.stop()
        assert not ctx.started

    def test_double_start_raises(self):
        """Starting twice should raise RuntimeError."""
        ctx = TransportContext()
        ctx.start(alpn="h3")
        with pytest.raises(RuntimeError, match="already started"):
            ctx.start(alpn="h3")
        ctx.stop()

    def test_stop_before_start(self):
        """Stopping before starting should be a no-op."""
        ctx = TransportContext()
        ctx.stop()  # Should not raise
        assert not ctx.started

    def test_dealloc_stops_thread(self):
        """Garbage collecting a started context should not crash."""
        ctx = TransportContext()
        ctx.start(alpn="h3")
        # Wait for thread to be ready
        for _ in range(100):
            if ctx.thread_ready:
                break
            time.sleep(0.01)
        # Drop reference — __dealloc__ should clean up
        del ctx

    def test_eventfd_valid(self):
        """eventfd should be a valid file descriptor."""
        ctx = TransportContext()
        assert ctx.eventfd >= 0
        ctx.start(alpn="h3")
        # eventfd should still be valid after start
        assert ctx.eventfd >= 0
        ctx.stop()

    def test_wake_up_without_start_is_noop(self):
        """wake_up before start is a no-op (teardown-race friendly).
        Originally raised RuntimeError; changed in perf-0.3.2 so the
        Phase-7 push_* callers don't crash when transport is stopping."""
        ctx = TransportContext()
        assert ctx.wake_up() is None

    def test_wake_up_after_start(self):
        """wake_up should succeed when the thread is running."""
        ctx = TransportContext()
        ctx.start(alpn="h3")
        for _ in range(100):
            if ctx.thread_ready:
                break
            time.sleep(0.01)
        ctx.wake_up()  # Should not raise
        ctx.stop()

    def test_rx_event_ring_receives_ready_event(self):
        """The network thread should push a READY event to RX event ring."""
        ctx = TransportContext()
        ctx.start(alpn="h3")

        # Wait for thread ready
        for _ in range(100):
            if ctx.thread_ready:
                break
            time.sleep(0.01)
        assert ctx.thread_ready

        # Give a moment for the READY event to propagate
        time.sleep(0.05)

        events = ctx.drain_rx()
        # Should have at least one event (READY=6)
        ready_events = [e for e in events if e[0] == 6]  # SPSC_EVT_READY
        assert len(ready_events) >= 1, f"Expected READY event, got: {events}"

        ctx.stop()

    def test_create_connection_before_start_raises(self):
        """Creating a connection before start should raise."""
        ctx = TransportContext()
        with pytest.raises(RuntimeError, match="not started"):
            ctx.create_client_connection("127.0.0.1", 4433)

    def test_start_with_custom_port(self):
        """Start on a specific port."""
        ctx = TransportContext()
        ctx.start(port=14443, alpn="h3")
        for _ in range(100):
            if ctx.thread_ready:
                break
            time.sleep(0.01)
        assert ctx.thread_ready
        ctx.stop()

    def test_start_with_idle_timeout(self):
        """Start with a custom idle timeout."""
        ctx = TransportContext()
        ctx.start(alpn="h3", idle_timeout_ms=5000)
        assert ctx.started
        ctx.stop()

    def test_stop_drain_is_bounded(self):
        """stop() waits for queued TX events but never indefinitely.

        delete_network_thread discards whatever is left in the ring, so a
        close pushed just before stop() would never be handed to picoquic.
        The wait has to be bounded: a teardown that hangs is worse than a
        dropped frame.
        """
        ctx = TransportContext(tx_ring_cap=2)
        ctx.start(alpn="h3")
        assert ctx.started
        t0 = time.monotonic()
        ctx.stop(drain_timeout=0.05)
        assert time.monotonic() - t0 < 2.0, "stop() exceeded its drain bound"
        assert not ctx.started

    def test_stop_without_a_thread_does_not_wait(self):
        """An unstarted context has no worker, so a queued event can
        never drain — stop() must not spend its bound waiting."""
        ctx = TransportContext(tx_ring_cap=2)
        assert ctx.set_stream_priority(0xDEADBEEF, 0, 5) == 0
        assert ctx.tx_event_ring_count == 1
        t0 = time.monotonic()
        ctx.stop(drain_timeout=5.0)
        assert time.monotonic() - t0 < 0.5, "waited despite having no worker"


SPSC_EVT_TX_OPEN_FLOW_CONTROL = 143
# Never dereferenced: the liveness guard compares it against picoquic's list.
BOGUS_CNX = 0xDEADBEEF


def _wait_counter(ctx, key, target, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ctx.counters[key] >= target:
            break
        time.sleep(0.01)
    return ctx.counters[key]


class TestDeadCnxDrop:

    def test_open_flow_control_on_dead_cnx_releases_sc_ref(self):
        """OPEN_FLOW_CONTROL holds an sc reference; dropping it on a dead cnx
        must release that reference."""
        import gc
        from aiopquic._binding._transport import (
            stream_ctx_create, stream_ctx_destroy,
        )

        ctx = TransportContext()
        ctx.start(alpn="h3")
        gc.collect()
        gc.disable()
        try:
            dropped = ctx.counters['tx_event_dropped_dead_cnx']
            destroyed = ctx.counters['sc_destroyed_total']
            sc = stream_ctx_create()
            ctx.push_tx_event(SPSC_EVT_TX_OPEN_FLOW_CONTROL, 0,
                              cnx_ptr=BOGUS_CNX, stream_ctx=sc)
            stream_ctx_destroy(sc)  # the event's reference is the last
            ctx.wake_up()
            assert _wait_counter(ctx, 'tx_event_dropped_dead_cnx',
                                 dropped + 1) == dropped + 1
            assert ctx.counters['sc_destroyed_total'] == destroyed + 1
            assert ctx.counters['sc_destroy_fc_credit_dead_cnx'] == 1
        finally:
            gc.enable()
            ctx.stop()


def test_tx_data_backlog_sums_rings_and_prunes_empty_fin():
    """tx_data_backlog equals the per-stream ring sum; FINed streams with
    an empty ring leave fin_scs, others stay."""
    from aiopquic._binding._transport import (
        stream_buf_pop_to_bytes, stream_ctx_create, stream_ctx_destroy,
        stream_ctx_get_tx, stream_ctx_send_data)
    t = TransportContext()
    scs = [stream_ctx_create() for _ in range(5)]
    try:
        for i, sc in enumerate(scs[:4]):
            assert stream_ctx_send_data(sc, b"x" * (1000 * (i + 1)),
                                        1 << 16, False) == 1
        stream_buf_pop_to_bytes(stream_ctx_get_tx(scs[3]), 4000)
        open_scs = {0: scs[0], 4: scs[1]}
        fin_scs = {8: scs[2], 12: scs[3], 16: scs[4]}
        expect = sum(t.tx_data_ring_used(sc) for sc in scs)
        assert expect == 1000 + 2000 + 3000
        assert t.tx_data_backlog(open_scs, fin_scs) == expect
        assert fin_scs == {8: scs[2]}
        assert open_scs == {0: scs[0], 4: scs[1]}
        assert t.tx_data_backlog(open_scs) == 3000
        assert t.tx_data_backlog({}, {}) == 0
        assert t.tx_data_backlog({0: 0}) == 0
    finally:
        for sc in scs:
            tx = stream_ctx_get_tx(sc)
            if tx:
                stream_buf_pop_to_bytes(tx, 1 << 16)
            stream_ctx_destroy(sc)
