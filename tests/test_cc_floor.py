"""bbr1-floor and bbr-floor: bbr1 or bbr with a floor above the media rate,
capped below the bottleneck, released on queue growth or an outage longer
than the outage span. Rates in path_quality() are bytes per second."""
import asyncio
import os
import random
import ssl
import time

import pytest

from aiopquic._binding._transport import (
    _cc_floor_bin_len, _cc_floor_bin_limited, _cc_floor_bin_media,
    _cc_floor_cap_agree, _cc_floor_cap_evidence, _cc_floor_clamp,
    _cc_floor_growth, _cc_floor_hold, _cc_floor_inner_options,
    _cc_floor_options, _cc_floor_overhead, _cc_floor_queue_guard,
    _cc_floor_raise_min_rtt, _cc_floor_rate, _cc_floor_reset_inner_state,
    _cc_floor_ride, _cc_floor_span)
from aiopquic.asyncio import QuicConnectionProtocol, connect, serve
from aiopquic.quic.configuration import QuicConfiguration
from aiopquic.quic.events import StreamDataReceived

from ._ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
ALPN = "hq-interop"
ALGOS = ["bbr1-floor", "bbr-floor"]

MEDIA_BPS = 4_000_000
TICK = 0.01
ENGAGED, QUEUE_GUARD, LOSS_GUARD, RIDE = 0x100, 0x200, 0x400, 0x800
CAP, MIN_RTT_SYNC = 0x1000, 0x2000
NONE, PENDING, STEP, QUEUE = 0, 1, 2, 3


def _steps(cc_state):
    return cc_state >> 16 & 0xff


def _syncs(cc_state):
    return cc_state >> 24 & 0xff

pytestmark = pytest.mark.skipif(not os.path.exists(CERT_FILE),
                                reason="picoquic certs not found")


@pytest.mark.parametrize("opts,expected", [
    ("", (0.0, 0)),
    ("K1.5", (1.5, 0)),
    ("R20000000", (0.0, 20_000_000)),
    ("K2R8000000", (2.0, 8_000_000)),
    ("T50000Q0.02K1.1", (1.1, 0)),
    ("zzK1.75zz", (1.75, 0)),
    ("K.5", (0.5, 0)),
    ("K1.2.3", (1.2, 0)),
    ("K", (0.0, 0)),
    ("Kx", (0.0, 0)),
    ("K0", (0.0, 0)),
    ("K99", (0.0, 0)),
    ("R", (0.0, 0)),
    ("R-5", (0.0, 0)),
    ("R" + "9" * 30, (0.0, 0)),
    ("R1000000000000", (0.0, 1_000_000_000_000)),
    ("R1000000000001", (0.0, 0)),
    ("K1.5R", (1.5, 0)),
    ("L600", (0.0, 0, 600)),
    ("K1.2R20000000L320", (1.2, 20_000_000, 320)),
    ("L0", (0.0, 0, 0)),
    ("L", (0.0, 0, 0)),
    ("L600000", (0.0, 0, 600_000)),
    ("L600001", (0.0, 0, 0)),
    ("O0", (0.0, 0, 0, 0)),
    ("O1500", (0.0, 0, 0, 1500)),
    ("K1.2L320O500", (1.2, 0, 320, 500)),
    ("O", (0.0, 0, 0, None)),
    ("O600001", (0.0, 0, 0, None)),
])
def test_option_string(opts, expected):
    k, rate_bps, budget_ms, span_ms = _cc_floor_options(opts)
    want = expected + (0, None)[len(expected) - 2:]
    assert (k, rate_bps, budget_ms, span_ms) == (
        pytest.approx(want[0]), want[1], want[2], want[3])


@pytest.mark.parametrize("opts,expected", [
    ("K1.5R20000000L320", ""),
    ("T50000Q0.02K1.1", "T50000Q0.02"),
    ("K1.2T5R4000000Q0.5L600x", "T5Q0.5x"),
    ("O500T5O0Q0.5", "T5Q0.5"),
    ("", ""),
])
def test_inner_options_drop_the_floor_fields(opts, expected):
    assert _cc_floor_inner_options(opts) == expected


BIG = 10**12


@pytest.mark.parametrize("args,expected", [
    # media, k, loss, loss_min, bw_max
    ((0, 0.0, 0.0, 0.0, BIG), 0),
    # Headroom = loss / (1 - loss) + 5%, at most 100%.
    ((1000, 0.0, 0.0, 0.0, BIG), 1050),
    ((1000, 0.0, 0.2, 0.0, BIG), 1300),
    ((1000, 0.0, 0.45, 0.0, BIG), 1868),
    ((1000, 0.0, 0.9, 0.0, BIG), 2000),
    # K fixes the ratio.
    ((1000, 1.5, 0.2, 0.0, BIG), 1500),
    ((1000, 0.5, 0.0, 0.0, BIG), 500),
    # Capped at bw_max / (1 - loss_min) ...
    ((1000, 0.0, 0.0, 0.0, 1020), 1020),
    ((1000, 0.0, 0.2, 0.0, 1270), 1270),
    ((1000, 0.0, 0.2, 0.2, 1000), 1250),
    ((1000, 0.0, 0.2, 0.9, 1000), 1300),
    ((1000, 2.0, 0.0, 0.0, 1500), 1500),
    # ... but never below the wire need, media x (1 + loss / (1 - loss)):
    # the media plus the lost share resent.
    ((1000, 0.0, 0.2, 0.0, 1100), 1250),
    ((1000, 0.0, 0.2, 0.0, 900), 1250),
    ((1000, 0.0, 0.2, 0.0, 0), 1250),
    ((1000, 0.0, 0.0, 0.0, 0), 1000),
    ((1000, 0.0, 0.9, 0.0, 0), 2000),
    # K fixes the ratio: media, or K x media for K < 1.
    ((1000, 1.5, 0.2, 0.0, 900), 1000),
    ((1000, 0.5, 0.0, 0.0, 100), 500),
])
def test_floor_rate(args, expected):
    assert abs(_cc_floor_rate(*args) - expected) <= 1


@pytest.mark.parametrize("held,base,wmin,expected", [
    # 40 ms baseline: growth limit max(10 ms, 10 ms), cleared at 5 ms.
    (False, 40_000, 50_000, False),
    (False, 40_000, 50_001, True),
    (True, 40_000, 45_001, True),
    (True, 40_000, 45_000, False),
    (True, 40_000, 30_000, False),
    # 400 ms baseline: limit 100 ms.
    (False, 400_000, 490_000, False),
    (False, 400_000, 500_001, True),
    (True, 400_000, 449_000, False),
    # 1 ms baseline: the 10 ms minimum.
    (False, 1_000, 11_001, True),
    # No baseline or no window yet: unchanged.
    (True, 0, 500_000, True),
    (False, 0, 500_000, False),
    (True, 40_000, 2**64 - 1, True),
])
def test_queue_guard(held, base, wmin, expected):
    assert _cc_floor_queue_guard(held, base, wmin) is expected


@pytest.mark.parametrize("held,base,wmin,budget,expected", [
    # 30 ms baseline, 600 ms budget: growth allowed up to 540 ms.
    (False, 30_000, 560_000, 600_000, False),
    (False, 30_000, 570_001, 600_000, True),
    (True, 30_000, 300_001, 600_000, True),
    (True, 30_000, 300_000, 600_000, False),
    # 80 ms baseline, 320 ms budget: 160 ms.
    (False, 80_000, 240_000, 320_000, False),
    (False, 80_000, 240_001, 320_000, True),
    # A budget under the default limit leaves it: max(base / 4, 10 ms).
    (False, 400_000, 500_001, 900_000, True),
    (False, 40_000, 50_001, 60_000, True),
    (False, 40_000, 50_001, 0, True),
])
def test_queue_guard_follows_the_latency_budget(held, base, wmin, budget, expected):
    assert _cc_floor_queue_guard(held, base, wmin, budget) is expected


@pytest.mark.parametrize("base,pp,prev,sent,delivered,expected", [
    # 40 ms baseline: limit 10 ms.
    (40_000, 41_000, 50_000, 100, 100, NONE),
    (40_000, 41_000, 2**64 - 1, 100, 100, NONE),
    (0, 90_000, 90_000, 100, 100, NONE),
    # First window over the limit: one more decides.
    (40_000, 41_000, 100_000, 100, 100, PENDING),
    (40_000, 2**64 - 1, 100_000, 100, 100, PENDING),
    # Over the limit and settled, all sent bytes delivered: a delay step.
    (40_000, 100_000, 100_000, 100, 100, STEP),
    (40_000, 100_000, 105_000, 1000, 875, STEP),
    (40_000, 105_000, 100_000, 100, 100, STEP),
    # Still rising by half the limit, or delivery behind sending: a queue.
    (40_000, 100_000, 105_001, 100, 100, QUEUE),
    (40_000, 100_000, 100_000, 1000, 874, QUEUE),
])
def test_growth_tells_a_delay_step_from_queue_growth(base, pp, prev, sent,
                                                    delivered, expected):
    assert _cc_floor_growth(base, pp, prev, sent, delivered) == expected


def test_growth_limit_follows_the_latency_budget():
    # 30 ms baseline, 600 ms budget: limit 540 ms.
    assert _cc_floor_growth(30_000, 560_000, 560_000, 1, 1, 600_000) == NONE
    assert _cc_floor_growth(30_000, 600_000, 600_000, 1, 1, 600_000) == STEP
    assert _cc_floor_growth(30_000, 600_000, 900_000, 1, 1, 600_000) == QUEUE


@pytest.mark.parametrize("sent,lost,app,prev,expected", [
    # Bytes sent less lost (resent) over new app bytes.
    (1_040_000, 0, 1_000_000, 1.0, 1.04),
    (1_240_000, 200_000, 1_000_000, 1.0, 1.04),
    # Bounded to 1-1.25.
    (900_000, 0, 1_000_000, 1.0, 1.0),
    (2_000_000, 0, 1_000_000, 1.0, 1.25),
    (100_000, 200_000, 1_000_000, 1.0, 1.0),
    # Too few app bytes: the previous value.
    (60_000, 0, 50_000, 1.07, 1.07),
])
def test_overhead(sent, lost, app, prev, expected):
    assert _cc_floor_overhead(sent, lost, app, prev) == pytest.approx(expected)


@pytest.mark.parametrize("args,expected", [
    # bytes, cwnd-limited bytes, media, estimate, lowest pacing
    ((1000, 0, 500, 1000, 2000), False),     # app-limited, well under pacing
    ((1000, 251, 500, 1000, 2000), True),    # over 1/4 cwnd-limited
    ((1000, 250, 500, 1000, 2000), False),
    ((1000, 0, 500, 1000, 530), True),       # at the pacing rate
    ((1000, 0, 500, 1000, 534), False),
    ((1000, 0, 1100, 1000, 1100), False),    # above the estimate: may raise
    ((1000, 0, 500, 1000, 0), False),        # no pacing seen
])
def test_starved_bins_never_lower_the_estimate(args, expected):
    assert _cc_floor_bin_limited(*args) is expected


@pytest.mark.parametrize("est_needed,overhead_valid,srtt,expected", [
    (False, True, 40_000, 1_000_000),
    (True, True, 40_000, 100_000),
    (False, False, 40_000, 100_000),
    (True, False, 200_000, 400_000),
    (True, True, 800_000, 1_000_000),
])
def test_bins_are_short_until_the_estimate_settles(est_needed, overhead_valid,
                                                   srtt, expected):
    assert _cc_floor_bin_len(est_needed, overhead_valid, srtt) == expected


@pytest.mark.parametrize("min_rtt,rtt,expected", [
    (40_000, 100_000, (True, 100_000, 5)),
    (100_000, 100_000, (False, 100_000, 1)),
    (120_000, 100_000, (False, 120_000, 1)),
    (2**64 - 1, 100_000, (False, 2**64 - 1, 1)),  # no sample yet
    (40_000, 0, (False, 40_000, 1)),
])
def test_raise_min_rtt(min_rtt, rtt, expected):
    assert _cc_floor_raise_min_rtt(min_rtt, 1, rtt, 5) == expected


@pytest.mark.parametrize("args,expected", [
    # sent, delivered, floor_sent, rtt_max, base: 40 ms base, 5 ms rise.
    ((1250, 1000, 1000, 46_000, 40_000), True),
    ((1062, 1000, 900, 46_000, 40_000), False),   # sent under 17/16 delivered
    ((1063, 1000, 900, 46_000, 40_000), True),
    ((1250, 1000, 1112, 46_000, 40_000), False),  # not pushing past the floor
    ((1250, 1000, 1000, 45_000, 40_000), False),  # no queue
    ((1250, 1000, 1000, 46_000, 0), False),       # no baseline
    ((1250, 0, 1000, 46_000, 40_000), False),
    ((1250, 1000, 1000, 3_001, 1_000), True),     # 2 ms minimum rise
])
def test_cap_evidence(args, expected):
    assert _cc_floor_cap_evidence(*args) is expected


@pytest.mark.parametrize("cand,cand_time,rate,now,expected", [
    (1000, 0, 1100, 1_000_000, True),
    (1000, 0, 875, 2_000_000, True),
    (1000, 0, 1126, 1_000_000, False),
    (1000, 0, 1000, 2_000_001, False),
    (0, 0, 1000, 1_000_000, False),
])
def test_cap_needs_two_agreeing_windows(cand, cand_time, rate, now, expected):
    assert _cc_floor_cap_agree(cand, cand_time, rate, now) is expected


@pytest.mark.parametrize("pacing,floor,cap,expected", [
    (1250.0, 900.0, 1000, 1000.0),   # probe gain held at the cap
    (950.0, 900.0, 1000, 950.0),
    (1250.0, 1100.0, 1000, 1100.0),  # never under the floor
    (1250.0, 900.0, 0, 1250.0),      # no cap
])
def test_clamp(pacing, floor, cap, expected):
    assert _cc_floor_clamp(pacing, floor, cap) == expected


@pytest.mark.parametrize("opts,expected", [
    # bbr1's H option: Startup on a long RTT (state 4) at a 100 ms min RTT.
    ("H", 4),
    ("K1.5R4000000L320O500H", 4),
    ("", 0),
    ("K1.5R4000000", 0),
])
def test_reset_rereads_the_inner_options(opts, expected):
    # bbr1 re-reads its option string on a reset; the floor must keep it.
    assert _cc_floor_reset_inner_state(opts) == expected


@pytest.mark.parametrize("nbytes,app_bytes,duration,expected", [
    # All acked bytes of a counted bin, not only the app-limited ones.
    (2_500_000, 2_500_000, 1_000_000, 2_500_000),
    (2_500_000, 2_000_000, 1_000_000, 2_500_000),
    (2_500_000, 1_875_000, 1_000_000, 2_500_000),
    (2_500_000, 2_500_000, 1_250_000, 2_000_000),
    # Under 3/4 app-limited, or empty: not counted.
    (2_500_000, 1_874_999, 1_000_000, 0),
    (0, 0, 1_000_000, 0),
    (1000, 1000, 0, 0),
])
def test_bin_media(nbytes, app_bytes, duration, expected):
    assert _cc_floor_bin_media(nbytes, app_bytes, duration) == expected


@pytest.mark.parametrize("span_opt,budget,rtt_min,expected", [
    (None, 0, 80_000, 320_000),       # 4 x min RTT
    (None, 320_000, 80_000, 320_000),  # the latency budget
    (None, 1_600_000, 400_000, 1_600_000),
    (500_000, 320_000, 80_000, 500_000),  # O wins
    (0, 320_000, 80_000, 0),              # O0: off
])
def test_outage_span(span_opt, budget, rtt_min, expected):
    assert _cc_floor_span(span_opt, budget, rtt_min) == expected


# 20 Mb/s media x 1.14 on a ~24 Mb/s bottleneck, 400 ms RTT.
FLOOR = 2_900_000.0
SRTT = 400_000


@pytest.mark.parametrize("inner_pacing,phase", [
    (2_260_000, "bbr1 ProbeBW drain, 0.75 x BtlBw"),
    (2_710_000, "bbr ProbeBW_DOWN, 0.9 x bw"),
    (1_045_000, "bbr1 Drain after Startup, 1 / 2.89 x BtlBw"),
    (3_000, "after a timeout"),
])
def test_hold_lifts_pacing_in_every_inner_phase(inner_pacing, phase):
    pacing, _ = _cc_floor_hold(inner_pacing, 100_000, FLOOR, SRTT, 0)
    assert pacing == FLOOR, phase


def test_hold_never_lowers_the_inner_algorithm():
    pacing, cwin = _cc_floor_hold(3_760_000, 9_000_000, FLOOR, SRTT, 1_600_000)
    assert (pacing, cwin) == (3_760_000, 9_000_000)


@pytest.mark.parametrize("span,expected", [
    # rate x (srtt + span): room to send at the floor through the span.
    (1_600_000, int(FLOOR * 2.0)),
    (320_000, int(FLOOR * 0.8)),
    # Never under 2 x BDP, the cwin without a span.
    (100_000, int(FLOOR * 0.8)),
    (0, int(FLOOR * 0.8)),
])
def test_hold_cwin_covers_the_outage_span(span, expected):
    # bbr1 sets cwin to the minimum on a timeout.
    _, cwin = _cc_floor_hold(3_000, 3072, FLOOR, SRTT, span)
    assert abs(cwin - expected) <= 1


@pytest.mark.parametrize("ack_engaged,since,now,span,recover,expected", [
    # 80 ms RTT, 200 ms PTO, 320 ms span; last feedback at 1 s.
    (True, 1_000_000, 1_150_000, 320_000, 0, False),   # within a PTO
    (True, 1_000_000, 1_250_000, 320_000, 0, True),    # outage
    (True, 1_000_000, 1_320_000, 320_000, 0, True),
    (True, 1_000_000, 1_320_001, 320_000, 0, False),   # past the span
    (False, 1_000_000, 1_250_000, 320_000, 0, False),  # not engaged
    (True, 1_000_000, 1_250_000, 0, 0, False),         # O0
    (True, 0, 1_250_000, 320_000, 0, False),           # no ack yet
    # After the outage, until recover_until.
    (False, 1_000_000, 1_500_000, 320_000, 1_600_000, True),
    (True, 1_000_000, 1_600_000, 320_000, 1_600_000, False),
])
def test_ride(ack_engaged, since, now, span, recover, expected):
    assert _cc_floor_ride(ack_engaged, since, now, 200_000, span,
                          recover) is expected


@pytest.mark.parametrize("algo", ALGOS)
def test_configuration_accepts_floor(algo):
    cfg = QuicConfiguration(congestion_control_algorithm=algo,
                            congestion_control_options="K1.5")
    assert cfg.congestion_control_algorithm == algo


class _Sink(QuicConnectionProtocol):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.received = 0

    def quic_event_received(self, event):
        if isinstance(event, StreamDataReceived):
            self.received += len(event.data)


class _Relay(asyncio.DatagramProtocol):
    """Client <-> server with a one-way `delay`; drops client packets at
    random while `loss` is set, and every packet while `down`, counting
    the client bytes dropped then in `down_bytes`. With `rate` (bytes/s),
    client packets queue behind a link of that rate."""

    def __init__(self, server_port, delay, loss=0.0):
        self.server_port = server_port
        self.delay = delay
        self.loss = loss
        self.rate = None
        self.tail = 0.0
        self.down = False
        self.down_bytes = 0
        self.client = None
        self.rng = random.Random(7)

    def connection_made(self, transport):
        self.transport = transport
        self.loop = asyncio.get_running_loop()

    def datagram_received(self, data, addr):
        from_server = addr[1] == self.server_port
        if not from_server:
            self.client = addr
            if self.loss and self.rng.random() < self.loss:
                return
        if self.down:
            if not from_server:
                self.down_bytes += len(data)
            return
        dst = self.client if from_server else ("127.0.0.1", self.server_port)
        if dst is None:
            return
        delay = self.delay
        if self.rate and not from_server:
            now = self.loop.time()
            self.tail = max(now, self.tail) + len(data) / self.rate
            delay += self.tail - now
        self.loop.call_later(delay, self.transport.sendto, data, dst)


async def _session(algo, opts, delay=None, loss=0.0):
    """A server sink, an optional relay, and a client configuration."""
    port = next_port()
    sinks = []

    def make(conn, stream_handler=None):
        sinks.append(_Sink(conn, stream_handler=stream_handler))
        return sinks[-1]

    scfg = QuicConfiguration(is_client=False, alpn_protocols=[ALPN])
    scfg.load_cert_chain(CERT_FILE, KEY_FILE)
    server = await serve("127.0.0.1", port, configuration=scfg,
                         create_protocol=make)
    relay = None
    dial = port
    if delay is not None:
        dial = next_port()
        _, relay = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Relay(port, delay, loss), local_addr=("127.0.0.1", dial))
    ccfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN],
                             verify_mode=ssl.CERT_NONE,
                             congestion_control_algorithm=algo,
                             congestion_control_options=opts)
    return server, relay, dial, ccfg, sinks


async def _fresh_quality(quic):
    """path_quality() as of now: a call returns the previous snapshot and
    asks for the next."""
    quic.path_quality()
    await asyncio.sleep(0.05)
    return quic.path_quality()


def _close(server, relay):
    if relay is not None:
        relay.transport.close()
    server.close()


async def _send_media(quic, seconds, on_tick=None, bps=MEDIA_BPS):
    """Writes `bps` of stream data in TICK slices for `seconds`."""
    sid = quic.get_next_available_stream_id()
    chunk = b"m" * int(bps / 8 * TICK)
    t0 = time.monotonic()
    sent = 0
    while (elapsed := time.monotonic() - t0) < seconds:
        while sent < (int(elapsed / TICK) + 1) * len(chunk):
            try:
                quic.send_stream_data(sid, chunk)
            except BufferError:
                break
            sent += len(chunk)
        if on_tick is not None:
            on_tick(elapsed)
        await asyncio.sleep(TICK)


@pytest.mark.parametrize("algo,opts", [
    ("bbr1-floor", None),
    ("bbr-floor", None),
    ("bbr1-floor", "K1.5R8000000"),
    ("bbr-floor", "K1.5R8000000"),
])
async def test_loopback_transfer_reports_inner_state(algo, opts):
    server, relay, port, ccfg, sinks = await _session(algo, opts)
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic
            sid = quic.get_next_available_stream_id()
            quic.send_stream_data(sid, b"y" * (1 << 20), end_stream=True)
            async with asyncio.timeout(10):
                while not (sinks and sinks[0].received == 1 << 20):
                    await asyncio.sleep(0.01)
            q = await _fresh_quality(quic)
            # bbr1: Startup..ProbeRTT (0-4); bbr: Startup..ProbeRTT (0-6).
            assert q["cc_state"] & 0xff in range(7), q
            if opts is not None:
                assert q["cc_state"] >> 32 == 1_000_000, q
                # K x media rate at most, capped by the delivery rate seen.
                assert 1_000_000 <= q["cc_param"] >> 32 <= 1_500_000, q
    finally:
        _close(server, relay)


@pytest.mark.parametrize("algo", ALGOS)
async def test_estimate_tracks_an_app_limited_stream(algo):
    server, relay, port, ccfg, sinks = await _session(algo, None)
    seen = []
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic

            def sample(elapsed):
                if elapsed > 2.5:
                    seen.append(quic.path_quality())

            await _send_media(quic, 4.0, sample)
    finally:
        _close(server, relay)
    q = seen[-1]
    estimate = q["cc_state"] >> 32
    floor = q["cc_param"] >> 32
    # Acked bytes carry QUIC framing on top of the stream bytes.
    assert 0.95 * MEDIA_BPS / 8 <= estimate <= 1.15 * MEDIA_BPS / 8, q
    assert q["cc_state"] & ENGAGED, q
    # No loss: 5% headroom.
    assert estimate <= floor <= 1.1 * estimate, q
    assert q["pacing_rate"] >= floor, q


async def _delivered_under_loss(algo, opts):
    """Stream bytes per second delivered over the last 3 s of 5 s at 25%
    random loss on a 40 ms path, and the client's last path_quality()."""
    server, relay, port, ccfg, sinks = await _session(algo, opts, 0.02, 0.25)
    marks = {}
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic

            def mark(elapsed):
                if "t2" not in marks and elapsed >= 2.0:
                    marks["t2"] = (time.monotonic(), sinks[0].received)

            await _send_media(quic, 5.0, mark)
            t2, rx2 = marks["t2"]
            rate = (sinks[0].received - rx2) / (time.monotonic() - t2)
            return rate, await _fresh_quality(quic)
    finally:
        _close(server, relay)


async def test_plain_bbr_falls_behind_under_loss():
    # Or the impairment in the floor test proves nothing. Plain bbr1 does
    # not back off on random loss, so bbr is the control.
    plain, _ = await _delivered_under_loss("bbr", None)
    assert plain < 0.6 * MEDIA_BPS / 8, plain


@pytest.mark.parametrize("algo", ALGOS)
@pytest.mark.parametrize("k", [None, 1.3])
async def test_floor_holds_the_media_rate_under_loss(algo, k):
    media = MEDIA_BPS / 8
    opts = f"R{MEDIA_BPS}" if k is None else f"K{k}R{MEDIA_BPS}"
    held, q = await _delivered_under_loss(algo, opts)
    assert held >= 0.85 * media, (held, q)
    assert q["cc_state"] & ENGAGED, q
    floor = q["cc_param"] >> 32
    if k is None:
        # 25% loss: 1 + 1/3 + 5%; the cap is not binding.
        assert 1.3 * media <= floor <= 1.5 * media, q
    else:
        # K x the wire rate: R x the measured overhead.
        assert 1.2 * media <= floor <= k * (q["cc_state"] >> 32) + 1, q


async def _trace(algo, opts, delay, seconds, on_tick=None, rate=None,
                 bps=MEDIA_BPS):
    """(elapsed, path_quality(), bytes received) samples while sending
    `bps` for `seconds` through a relay of one-way `delay` and optional
    `rate`; the first sample is taken right after the handshake."""
    server, relay, port, ccfg, sinks = await _session(algo, opts, delay)
    relay.rate = rate
    samples = []
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic
            samples.append((0.0, quic.path_quality(), 0))

            def tick(elapsed):
                if on_tick is not None:
                    on_tick(relay, elapsed)
                samples.append((elapsed, quic.path_quality(),
                                sinks[0].received if sinks else 0))

            await _send_media(quic, seconds, tick, bps)
    finally:
        _close(server, relay)
    return samples


def _received_at(samples, t):
    return max(rx for e, _, rx in samples if e <= t)


async def test_pinned_rate_seeds_the_floor_at_startup():
    # 200 ms RTT: plain bbr1 needs several RTTs of startup to reach the
    # media rate; the seeded floor paces at it from the first packet.
    media = MEDIA_BPS / 8
    seeded = await _trace("bbr1-floor", f"R{MEDIA_BPS}", 0.1, 1.0)
    plain = await _trace("bbr1", None, 0.1, 1.0)
    _, q, _ = seeded[0]
    assert q["cc_state"] & ENGAGED, q
    assert q["pacing_rate"] >= media, q
    assert q["cwin"] >= media * 0.2, q
    rx_seeded = _received_at(seeded, 0.6)
    rx_plain = _received_at(plain, 0.6)
    # Media written by 0.5 s has arrived one way later.
    assert rx_seeded >= 0.7 * media * 0.5, (rx_seeded, rx_plain)
    assert rx_plain < 0.5 * rx_seeded, (rx_seeded, rx_plain)


@pytest.mark.parametrize("algo", ALGOS)
async def test_estimate_engages_from_short_first_bins(algo):
    media = MEDIA_BPS / 8
    samples = await _trace(algo, None, 0.02, 1.0)
    early = [q for e, q, _ in samples if 0.5 <= e < 0.6]
    assert early, samples
    q = early[-1]
    assert q["cc_state"] & ENGAGED, q
    assert 0.9 * media <= q["cc_state"] >> 32 <= 1.25 * media, q


@pytest.mark.parametrize("algo", ALGOS)
async def test_floor_covers_the_wire_overhead(algo):
    media = MEDIA_BPS / 8
    samples = await _trace(algo, f"R{MEDIA_BPS}", 0.02, 2.5)
    _, q, _ = samples[-1]
    # R x the measured overhead: QUIC framing on top of the stream bytes.
    wire = q["cc_state"] >> 32
    assert 1.005 * media < wire <= 1.25 * media, q
    assert q["cc_param"] >> 32 >= wire, q
    assert q["pacing_rate"] >= q["cc_param"] >> 32, q


@pytest.mark.parametrize("algo", ALGOS)
async def test_delay_step_moves_the_baseline_instead_of_releasing(algo):
    # 40 ms -> 160 ms RTT and back, capacity unchanged.
    samples = await _trace(
        algo, f"R{MEDIA_BPS}", 0.02, 5.5,
        lambda relay, e: setattr(relay, "delay",
                                 0.08 if 1.5 <= e < 3.5 else 0.02))
    states = [(e, q.get("cc_state", 0)) for e, q, _ in samples]
    held = [s for e, s in states if 1.0 < e < 5.5]
    assert held and all(s & ENGAGED and not s & QUEUE_GUARD for s in held), states
    stepped = [s for e, s in states if 3.0 < e < 3.5]
    assert stepped and _steps(stepped[-1]) >= 1, states
    last = states[-1][1]
    if algo == "bbr1-floor":
        # bbr1's min RTT raised to the new baseline.
        assert last & MIN_RTT_SYNC and _syncs(last) >= 1, states
    else:
        assert not last & MIN_RTT_SYNC and _syncs(last) == 0, states


@pytest.mark.parametrize("algo", ALGOS)
async def test_rtt_growth_releases_the_floor_until_it_settles(algo):
    # RTT rising 200 ms/s from 1.5 s to 3.5 s: queue growth, not a step.
    samples = await _trace(
        algo, f"R{MEDIA_BPS}", 0.02, 6.0,
        lambda relay, e: setattr(relay, "delay",
                                 0.02 + 0.1 * (e - 1.5) if 1.5 <= e < 3.5 else 0.02))
    states = [(e, q.get("cc_state", 0)) for e, q, _ in samples]
    before = [s for e, s in states if 1.0 < e < 1.5]
    during = [s for e, s in states if 2.5 < e < 3.5]
    after = [s for e, s in states if e > 5.5]
    assert before and all(s & ENGAGED for s in before), states
    assert any(s & QUEUE_GUARD and not s & ENGAGED for s in during), states
    assert after and after[-1] & ENGAGED and not after[-1] & QUEUE_GUARD, states
    assert all(_steps(s) == 0 for _, s in states), states


@pytest.mark.parametrize("algo", ALGOS)
async def test_no_probing_into_a_known_cap(algo):
    # A link at 1.2 x the media rate and a sender with twice the media
    # rate to send; L keeps the queue guard out of the way. bbr probes
    # every 2-3 s, so the cap may first show at a probe after startup.
    cap = 1.2 * MEDIA_BPS / 8
    floor = await _trace(algo, f"R{MEDIA_BPS}L2000", 0.02, 6.0, rate=cap,
                         bps=2 * MEDIA_BPS)
    plain = await _trace("bbr1", None, 0.02, 5.0, rate=cap, bps=2 * MEDIA_BPS)
    late = [(e, q["cc_state"] >> 8 & 0xff, q["pacing_rate"] / cap)
            for e, q, _ in floor if e > 4.0]
    assert late and all(f & (CAP >> 8) for _, f, _ in late), late
    assert max(p for _, _, p in late) <= 1.05, late
    # The control: plain bbr1 probes past the cap.
    assert max(q["pacing_rate"] for e, q, _ in plain if e > 2.0) >= 1.15 * cap


@pytest.mark.parametrize("algo", ALGOS)
async def test_outage_releases_the_floor_until_it_clears(algo):
    server, relay, port, ccfg, sinks = await _session(
        algo, f"R{MEDIA_BPS}", 0.02)
    states = []
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic

            def tick(elapsed):
                relay.down = 1.0 <= elapsed < 2.0
                states.append((elapsed, quic.path_quality().get("cc_state", 0)))

            await _send_media(quic, 3.5, tick)
    finally:
        _close(server, relay)
    before = [s for t, s in states if 0.5 < t < 1.0]
    during = [s for t, s in states if 1.2 < t < 2.0]
    after = [s for t, s in states if t > 3.0]
    assert before and all(s & ENGAGED for s in before), states
    assert any(s & LOSS_GUARD and not s & ENGAGED for s in during), states
    assert after and after[-1] & ENGAGED, states


async def _through_outage(algo, opts):
    """A 600 ms outage at 1.0 s on a 40 ms path: client bytes sent into it,
    and the client's cc_state samples with times."""
    server, relay, port, ccfg, sinks = await _session(algo, opts, 0.02)
    states = []
    try:
        async with connect("127.0.0.1", port, configuration=ccfg) as client:
            quic = client._quic

            def tick(elapsed):
                relay.down = 1.0 <= elapsed < 1.6
                q = quic.path_quality()
                states.append((elapsed, q.get("cc_state", 0), q))

            await _send_media(quic, 3.0, tick)
    finally:
        _close(server, relay)
    return relay.down_bytes, states


@pytest.mark.parametrize("algo", ALGOS)
async def test_floor_rides_through_a_short_outage(algo):
    media = MEDIA_BPS / 8
    ridden, states = await _through_outage(algo, f"R{MEDIA_BPS}O1000")
    stopped, _ = await _through_outage(algo, f"R{MEDIA_BPS}O0")
    # Kept sending at about the media rate through the 600 ms.
    assert ridden >= 0.5 * media * 0.6, (ridden, stopped)
    assert stopped < 0.6 * ridden, (ridden, stopped)
    during = [s for t, s, _ in states if 1.2 < t < 1.6]
    assert during and all(s & ENGAGED and not s & LOSS_GUARD for s in during), states
    assert any(s & RIDE for s in during), states
    # Acks resume: the floor stays engaged, pacing at or above it.
    after = [(s, q) for t, s, q in states if t > 2.0]
    assert after and all(s & ENGAGED and not s & LOSS_GUARD for s, _ in after), after
    s, q = after[-1]
    assert q["pacing_rate"] >= q["cc_param"] >> 32, q
