"""Per-context pulled-bytes counters behind the TX gate.

Each case runs tests/tx_pulled_scenarios.py in a fresh process, so the
process-wide totals hold only that scenario's bytes.
"""
import os
import subprocess
import sys

import pytest

try:
    from ._ports import next_port
except ImportError:
    from _ports import next_port

CERTS_DIR = os.path.join(
    os.path.dirname(__file__), "..", "third_party", "picoquic", "certs")
CERT_FILE = os.path.join(CERTS_DIR, "cert.pem")
KEY_FILE = os.path.join(CERTS_DIR, "key.pem")
SCRIPT = os.path.join(os.path.dirname(__file__), "tx_pulled_scenarios.py")


def _run(*args):
    proc = subprocess.run([sys.executable, SCRIPT, *args],
                          capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stdout + proc.stderr[-4000:]
    return proc.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="workers=N is Linux-only")
@pytest.mark.skipif(not os.path.exists(CERT_FILE), reason="picoquic certs not found")
@pytest.mark.parametrize("kind", ["quic", "wt"])
def test_workers_account_every_byte(kind):
    """serve(workers=3) under traffic, with client transports destroyed while
    the others run: queued returns to 0, pushed == pulled + discarded, and
    each context's pulled bytes (WebTransport included) add up."""
    _run(kind, str(next_port()), CERT_FILE, KEY_FILE)


def test_contexts_past_the_slot_table_and_slot_reuse():
    _run("slots")


def test_sum_while_workers_write():
    _run("litmus")
