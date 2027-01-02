"""Lost-wake litmus: each wake protocol's two sides raced on two threads.

A lost wake leaves a writer parked or ring entries unseen with nobody to
wake for them; under load it shows up as a stall that only times out.
AIOPQUIC_LITMUS_N raises the round count for a longer soak.
"""
import os

import pytest

from aiopquic._binding._transport import _litmus, _litmus_classes

ROUNDS = int(os.environ.get("AIOPQUIC_LITMUS_N", "200000"))


@pytest.mark.parametrize("kind", [
    "rx_notify", "tx_wake", "rx_event", "tx_drain", "tx_ring", "dgram",
    "rx_drained",
])
def test_no_lost_wake(kind):
    assert _litmus(kind, ROUNDS) == 0


# Each side of each race in the need rounds, so a pass is not a run that
# never reached the racy window.
NEED_OUTCOMES = {
    "tx_need": ["take_none", "take_full", "take_need", "rearm_won",
                "saw_pull", "waits", "size_won", "size_lost"],
    "tx_refill": ["take_none", "take_need", "rearm_won", "rearm_lost",
                  "saw_pull", "waits"],
    "tx_mixed": ["take_next", "take_need", "rearm_won", "rearm_lost",
                 "saw_pull", "waits"],
    "tx_two": ["take_next", "take_need", "rearm_won",
               "rearm_lost", "size_won", "size_lost", "waits"],
}


@pytest.mark.parametrize("kind", sorted(NEED_OUTCOMES))
def test_need_rounds_lose_no_wake_and_reach_every_outcome(kind):
    lost, seen = _litmus_classes(kind, ROUNDS)
    assert lost == 0
    missed = [c for c in NEED_OUTCOMES[kind] if seen[c] == 0]
    assert not missed, (missed, seen)
