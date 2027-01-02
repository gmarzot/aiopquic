# AGENTS.md

`aiopquic` — Python/Cython binding to picoquic: QUIC and WebTransport for asyncio. Each
`TransportContext` runs picoquic on its own network thread and talks to the asyncio thread over
SPSC rings. The API is shaped like aioquic/qh3 but is not a drop-in replacement.

This file ships at the repo root and inside the installed package (`aiopquic/AGENTS.md`).

## Using aiopquic from an agent

`uv pip install aiopquic`, Python >= 3.12. Wheels: cp312–cp314, Linux x86_64/aarch64
(manylinux_2_34, OpenSSL 3.5 bundled) and macOS arm64; elsewhere the sdist builds (cmake, a C
compiler, OpenSSL headers). No Windows, no free-threaded 3.14t, no `py.typed`. Pre-releases need
an explicit specifier (`aiopquic>=0.5.0a3`) or `--pre`. Bug reports carry
`python -m aiopquic.versions` (picoquic/picotls SHAs, the OpenSSL actually loaded).

Import from `aiopquic.quic.configuration`, `aiopquic.quic.events`, `aiopquic.asyncio`,
`aiopquic.asyncio.webtransport`, `aiopquic.buffer`, `aiopquic.streamchain`, `aiopquic.exceptions`,
`aiopquic.qlog`. From `aiopquic._binding._transport` take only `TransportContext` (to share one),
the `KEX_*` ids and `counters`; everything else there, and raw pointers, are test paths.

- Raw QUIC: `async with connect(host, port, configuration=cfg, create_protocol=P) as p:`;
  `await serve(host, port, configuration=cfg, create_protocol=P)`. `P` subclasses
  `QuicConnectionProtocol` and overrides `quic_event_received`. `connect(..., engine=e)` with one
  `QuicClientEngine(sockets=N)` shares one network thread and RX ring across connections, each sending from
  one of N sockets on Linux (without `sockets`, or elsewhere, they share one); `e.close()` stops it.
- WebTransport: `async with connect_webtransport(host, port, path, sni=..., configuration=cfg) as
  wt:`, then `create_stream()`, `send_stream_data()`, `receive_stream_data(sid)`, `events()`.
  Once `receive_stream_data(sid)` has yielded a stream's FIN or reset, the stream's inbox is freed
  and a later call returns at once, but only until the native stream is destroyed; after that a
  later call waits forever. A reader closed earlier can be resumed by calling it again.
  `serve_webtransport(host, port, path, handler=h, cert_file=..., key_file=..., configuration=cfg)`
  calls `h(session)` per CONNECT. `WebTransportError` is a `ConnectionError`. The CONNECT sends
  `:protocol webtransport`, then `webtransport-h3` once on the same connection if a server that
  advertised SETTINGS_WT_ENABLED refuses it; `connect_protocol=` pins one token.
- `WebTransportSession.create_stream_nowait(bidir, initial=, end_stream=, priority=, chain=, order=,
  on_created=)` is `create_stream()` without waiting for the stream id: True once the create is
  submitted, False with nothing submitted when it would have to wait or the session is not open.
  `on_created(stream_id)` runs when the id arrives, 0 for a refused create. Pass `bidir` explicitly.
- `events()` queues a `WebTransportNewStream` per stream the peer opens; a `WebTransportSession`
  subclass that never reads `events()` sets `queue_new_streams = False`, or the queue grows by one
  per stream for the session's life.
- `StreamChain.parse_object_subgroup()` and `parse_object_subgroup_vi64()` raise `LengthFieldError`
  (an `OverflowError`; from `aiopquic.exceptions` or `aiopquic.streamchain`) for a KVP value past its
  block, and the vi64 one for a length no stream can carry (over 2^62-1), with `.field`, `.value`,
  `.limit` and `.offset`. The input is malformed; `StreamUnderflow` asks for more bytes.
- `reset_stream(sid, code, reliable_size=N)` (raw and WT) keeps the stream's first N bytes, for
  example a MoQT stream header, when both ends advertise RESET_STREAM_AT: on by default, raw QUIC
  can turn it off with `QuicConfiguration.reset_stream_at=False`; `reset_stream_at_negotiated()`
  reports it. Bytes not yet sent are sent first and nothing after them; without it, RESET_STREAM.
- `serve(..., retry=True)` validates client addresses with a Retry. `QuicConfiguration`:
  `cipher_suite`, `key_update_interval`, `supported_versions` (QUIC v2 by compatible version
  negotiation), `session_ticket_file` (resumption; with `connect(wait_connected=False)` writes
  before the handshake go out as 0-RTT), `batching` (off by default: when pacing holds a connection
  back, wait for up to 10 packets of credit and send them together: fewer sends, burstier pacing).
  `serve_webtransport(web_folder=)` serves files over HTTP/3.
- `serve`, `serve_dispatch` and `serve_webtransport(..., workers=N)` (Linux, fixed port) run N
  picoquic contexts on one port with SO_REUSEPORT; the kernel spreads new connections by 4-tuple
  and each stays on its worker, also when the client's address changes (NAT rebinding,
  migration): a socket filter delivers by connection ID. If the kernel refuses the filter, a
  warning says so, and a client that moves may land on another worker and be closed by its
  stateless reset. Workers share the reset seed and ticket key, so tickets, NEW_TOKEN and Retry
  tokens verify on any worker. `.transports` lists the workers.
- `serve_dispatch(...)` serves both on one UDP port by ALPN (`h3` is added to `alpn_protocols`).
  WebTransport subprotocols: `wt_available_protocols=` / `wt_supported_protocols=`. The server
  picks the client's first offer on its allowlist; an offer with no match is refused with HTTP 400.

**Lifecycle.** `TransportContext.start()` creates picoquic and its thread, once. `stop()` drains
the TX ring to picoquic (up to 50 ms), joins the thread and closes the wake fd (`eventfd` is then
-1; a later `start()` raises); it does not wait for the wire, so `aclose()` first when the peer
must see the close. `connect()` and `connect_webtransport()` own the transport they create and
exit through `aclose()`; with `transport=t` the caller owns `t`. A
WebTransport session built directly instead of through `connect_webtransport()` must
`await session.detach()` after `aclose()` and before `transport.stop()`, or its transport's
event dispatcher (and the transport's rings) is held for the life of the process, and its loop
reader outlives the fd.

**Close events.** One `ConnectionTerminated` per connection; `frame_type` None = peer application
close, 0 = transport close; `reason_phrase` is the peer's. `WebTransportSessionClosed.connection_closed`
is True when the QUIC connection closed, not just the session.

**Threading.** One network thread per `TransportContext`. Call everything on a transport, `stop()`
included, from its event loop's thread: each TX ring has one producer and the producer side relies
on the GIL.

**Certificates.** Clients verify the chain and name against certifi's roots by default. Private CA:
`QuicConfiguration.cafile` or `connect_webtransport(ca_file=)`. Accept anything:
`verify_mode=ssl.CERT_NONE` or `verify_peer=False`. Mutual TLS: a `QuicConfiguration` given to
`serve`, `serve_dispatch` or `serve_webtransport` with `verify_mode=ssl.CERT_REQUIRED` (or
`CERT_OPTIONAL`, which admits a client without one) and `cafile=` (the client CA, required) asks
every client for a certificate, whatever its `is_client` says, on raw QUIC and WebTransport alike; a
client presents `load_cert_chain(cert, key)` (unencrypted key).
`peer_certificate(binary_form=False)` on `QuicConnection` and `WebTransportSession` returns the
verified certificate as a `getpeercert()` dict, or DER, or None. A refused client gets
`ConnectionError` (`WebTransportError`) with the TLS alert as code 0x100 + alert (0x174 no
certificate, 0x130 unknown CA). Such a server does no resumption or 0-RTT. Clients never expose the
server's certificate. No revocation (CRL or OCSP) checking is done. Only roots (or pinned
self-signed peers) in `cafile` are trust anchors: a `cafile` holding only an intermediate refuses
every client.

**Congestion control.** Default `"bbr"` (v3); `None` is picoquic's `newreno`. Names, matched exactly:
`newreno` (alias `reno`), `cubic`, `dcubic`, `fast`, `bbr` (v3), `bbr1`, `prague`, `c4`. An unknown
name (`"BBR1"` among them) raises `ValueError` from `QuicConfiguration` and at transport start.

**Datagrams** are on by default. `send_datagram_frame(data)` returns `len(data)`, or 0 when the
record ring is full: wait on `get_datagram_tx_drain_event()` and resend the same payload. An empty
payload raises `ValueError`.
`max_datagram_payload()` is the largest payload one datagram carries (0 = not negotiated). On
`WebTransportSession` it is the connection's less the session's stream-ID prefix (1 byte while the
session's stream ID is under 256), and `send_datagram_frame` raises `ValueError` above it.

**Priority.** `set_stream_priority(sid, p)`: 0 highest, 255 lowest, picoquic default 9; the low bit
picks round robin (even) or FIFO by stream id (odd) among equal priorities. A return of 1 means the
TX event ring was full and nothing applied. `set_datagram_priority(p)` (on `QuicConnection` and
`WebTransportSession`, per connection) places datagrams on the same scale: higher-priority streams go
first, lower ones only when no datagram waits, equal ones take turns. Defaults:
`set_default_stream_priority` / `set_default_datagram_priority`, for connections or streams created
after the call. `set_stream_chain(sid, chain, order)` (`QuicConnection`, `WebTransportSession`; also
`chain=`/`order=` on `send_stream_data` and `create_stream`) sends the streams of a chain one at a
time by (order, stream id): only the chain's lowest stream with data is active, and the next takes
over when it drains, ends or resets, so the chain shares its priority level as one stream. A chain is
its id on one connection; chain 0 takes a stream out. Same return as `set_stream_priority`.
`set_congestion_control_algorithm(name, options=None)` (`QuicConnection`, `WebTransportSession`, per
connection) switches congestion control, seeding the new algorithm with each path's previous window.

**Addresses.** `peer_address()` / `local_address()` on `QuicConnection` and
`WebTransportSession` return `(host, port)` (IPv4-mapped IPv6 as IPv4), or None before the
connection is known and after it closes. A server has them from its first event or handler call.

**What the client sent.** On a server, from its first event or handler call and still after the
close: `QuicConnection.sni` and `.offered_alpns`; `WebTransportSession.sni`, `.authority`, `.path`
(with the query, which may hold a token), `.origin` and `.offered_protocols`
(WT-Available-Protocols). None or `[]` when the client sent none, and on a client. Unverified peer
input: any characters, control characters included, so escape them in a log; invalid UTF-8 is
replaced. Cut at 255 bytes (`sni`), 512 (`authority`, `origin`) and 1,024 (`path`); a list leaves
out the names past 1,024 bytes in all. A client refused before a session exists (no common ALPN or
WebTransport protocol, wrong path) is not reported.

**TX backpressure.** `send_stream_data()` is all-or-nothing: `BufferError` commits nothing, so
resend the same buffer; `ValueError` means one write exceeds `stream_ring_cap` (4 MiB).
`await send_stream_data_drained()` does the waiting, woken once the write fits. `StreamRingFull`
(`aiopquic.exceptions`, a `BufferError`) means the stream's own ring is full and
`get_tx_data_drain_event(sid)` wakes on the next pull; any other `BufferError` from a send is the
TX event ring. For a byte budget below ring-full use
`tx_data_ring_used(sid)` with `get_tx_data_drain_event(sid)` / `set_tx_data_drain_pending()`.
`tx_sent_bytes(sid)` is the stream's cumulative bytes picoquic has taken into packets: an offset
has left the ring once it is exceeded.

**Fanout.** `from aiopquic.fanout import DestSet, FANOUT_*`. `TransportContext.fanout(dests, data,
end_stream)` writes the same bytes to every stream of a `DestSet(transport)` in one call;
`fanout_datagram(dests, data)` queues one datagram per entry of a `DestSet(transport, datagram=True)`.
`add(conn, sid)` (after the stream's first write) or `add_datagram(conn)` takes a `QuicConnection` or
`WebTransportSession` of that transport and returns an index, or None for a closed session or an
unknown or ended stream; a conn of another transport or the wrong set kind raises `ValueError`. An
index names one add: `remove(index)` returns False, and changes nothing, once its slot was reused.
Each destination takes all of a write or none; the return is None or `[(index, code)]` with
`FANOUT_EVENT_RING_FULL`, `FANOUT_RING_FULL`, `FANOUT_TOO_LARGE`, `FANOUT_GONE` (FIN'd by any writer,
reset, stopped, or closed) or `FANOUT_NO_MEMORY`. One TX event per call carries the streams it
re-arms, so a set may hold more streams than the TX event ring has entries. A refused destination
must be served another way or removed; the set never drops one itself. `conn.transport` is the
TransportContext (shard) a connection or session runs on: key per-shard sets by it,
`DestSet(conn.transport)`.
This API (`aiopquic.fanout`, `DestSet.add/add_datagram/remove`, `fanout()`, `fanout_datagram()`, the
`FANOUT_*` codes and the semantics above) is stable for 0.8.x: one TransportContext per `DestSet`,
used from the asyncio thread only. A None return means admitted, not delivered.
`fanout_open(conns, data, end_stream, priority=, chain=, order=, on_created=)` is provisional, outside that
promise: it opens a new uni stream on each connection or session of a list (one transport) and writes the
same bytes, priority and chain to each, all or nothing per connection; the return is None or `[(i, code)]`,
`i` the position in the list, and a refused connection has no stream. `on_created(i, stream_id)` reports
each stream: raw QUIC before the call returns, WebTransport when the create's reply arrives (0: refused).
Its streams can then join a `DestSet` for the writes after the first.

## Layout

| Path | What |
|---|---|
| `src/aiopquic/quic/` | `QuicConfiguration` (every knob, its default and why), `QuicConnection`, `QuicEngine` (server demux), events |
| `src/aiopquic/asyncio/` | `connect`, `serve`, the protocol class, `dispatch.py` (one-port dual stack), `webtransport.py` |
| `src/aiopquic/buffer.py`, `streamchain.py` | re-exports of the Cython codecs: varint, draft-18 vi64, MoQT subgroup objects |
| `src/aiopquic/_binding/_transport.pyx` | `TransportContext`, `StreamChunk`, `WebTransportSessionState`, the RX drain loops |
| `src/aiopquic/_binding/c/` | worker-thread C: `client_loop.h` (client loop with many sockets), `callback.h` (raw callback, TX dispatch), `h3wt_callback.h` (WebTransport), ring and stream-context headers |
| `third_party/`, `patches/` | submodules picoquic, picotls, liburing; picoquic patches |
| `tests/` | pytest suite; `interop/` peer stacks; `bench/` opt-in |
| `DATAFLOW.md`, `PERFORMANCE.md` | TX/RX/flow-control model, counters; numbers, build flags, tuning |

## Setup and build

    ./bootstrap_python.sh         # .venv: uv-managed CPython 3.14, Cython
    source .venv/bin/activate
    ./build.sh                    # reconcile submodules, build native if stale, relink, verify
    uv pip install -e '.[dev]'    # test extras

- `build.sh` installs editable into the **active** venv and fails unless the imported `aiopquic`
  is this tree. Use one venv per worktree; never point another project's venv at a work tree.
- Re-run it after any checkout or submodule bump. `--check` is a read-only doctor; `--native` only
  compiles. `.build_state` fingerprints submodule SHAs, patch files, flavor, compiler and
  `OPENSSL_ROOT_DIR`; binding sources always relink.
- `AIOPQUIC_PERF=1` (default) is host-tuned and not portable; `AIOPQUIC_WHEEL_BUILD=1` is portable
  (CI, wheels).
- `AIOPQUIC_MAX_PACKET_SIZE=9000 ./build.sh` compiles picoquic and the extension for packets up to
  that size (1536 to 65535, default 1536), for jumbo frames with `QuicConfiguration.mtu_max`. Every
  stored packet and receive buffer grows with it. `_transport.MAX_PACKET_SIZE` and
  `aiopquic.versions` show it.
- The Cython extensions add `-O3` after `$CFLAGS`, because setuptools replaces Python's CFLAGS
  with the environment's; `AIOPQUIC_PERF=0` leaves the caller's flags alone.
- AES-GCM is the main performance variable. x86_64 builds and wheels use picotls Fusion (CPUID-gated);
  elsewhere it is the linked OpenSSL. Linux wheels bundle 3.5; for parity build with
  `OPENSSL_ROOT_DIR=<3.5 prefix> ./build.sh`. Under a system Python run with `LD_LIBRARY_PATH=<3.5 prefix>/lib64`:
  its `ssl` module otherwise loads the system's OpenSSL first and the binding shares it. `aiopquic.versions`
  shows the one in use, and the first `start()` warns when it is older than the build's.
- Submodules are `ignore = dirty` because the build patches picoquic in place.
  `./update_submodules.sh` reports drift; `--advance` moves picoquic behind a rebuild and tests.

## Tests

    python -m pytest tests                                   # CI core tier
    python -m pytest tests -m native                         # picoquic's own suites
    python -m pytest tests/bench                             # opt-in benchmarks

- `interop` (public endpoints) and `native` are deselected by default; `-m native` or
  `-m interop` selects them.
- Ports come from `tests/_ports.next_port()`. `tests/interop/` peers need
  `pip install aioquic 'qh3<2'`.
- `tests/*_scenarios.py` are not collected: their tests run each scenario in a fresh process, so
  process-wide counters start at zero and a native crash takes only the child.
- `tests/test_chaos_close.py` drives seeded random stream/close interleavings over raw QUIC and
  WebTransport; `AIOPQUIC_CHAOS_SECONDS` lengthens it for soaks, `AIOPQUIC_CHAOS_SEED` replays.
- Every fix needs a test that fails without it: no vacuous passes, no fixed sleeps racing slow
  runners, no process-wide counter reads that earlier tests can skew.

## CI and releases

- `cicd.yml` runs on pull requests and on push to `main` only: a working branch gets CI once a PR
  is open from it. Jobs: `core` (ubuntu x86_64 and aarch64, macos × 3.12–3.14), `native`,
  `peer interop` (both Linux arches), `sanitizers`, `benchmark` (continue-on-error).
- `release.yml` (`workflow_dispatch`, `version` = `N.N.N[{a,b,rc}N]`) tags the dispatched ref's
  HEAD, tests the tag, builds the sdist and wheels, runs the core tier on the Linux wheels,
  publishes to TestPyPI then PyPI, and creates the GitHub release.
- `wheels-dry-run.yml` builds and tests the same wheels without publishing: on push to `main`, and
  by `workflow_dispatch` on any branch.
- Flow: work lands on the minor branch `gmarzot-X.Y.Z`; release candidates are tagged on it
  (`release.yml` dispatched on that branch). A final release squash-merges the branch's tracking
  PR to `main`, one commit per release, and `release.yml` tags it there. `main` is then merged
  back into the working branches, and the next minor branch starts from the release tag.
- Versions: release tags are squash commits outside the branches' history, so check what shipped
  with `git diff <commit> <tag>`, not ancestry. Dev builds version from the nearest tag
  (`setup.py`): after `vX.Y.ZrcN` they report `X.Y.Zrc(N+1).devM`, after `vX.Y.Z`
  `X.(Y+1).0.devM`. A minor branch keeps its rc numbering after its final release, so new work
  goes on the next minor branch. `python -m setuptools_scm` skips `setup.py`; use
  `python setup.py --version`.

## Conventions

- Comments say what the code does or why a non-obvious choice is necessary, in as few words as
  possible: no process narration, issue references or history. Same for YAML and shell.
- Product Python has no synchronous waits or polling sleeps; every wait ends on an event or on
  picoquic's timers.
- CHANGELOG.md: one bullet per change, stating the behavior; fixes start `Fix:`.
- Commits: `area: short statement` (`wt`, `quic`, `tls`, `rings`, `stream`, `dgram`, `dispatch`,
  `codec`, `tests`, `ci`, `deps`, `docs`).
- `[tool.ruff]`: line-length 100, `E`/`F`/`W`, `E501` ignored; CI does not lint.

## Native-code rules

- The network thread owns all picoquic state; after `start()` every picoquic call runs there,
  reached through a TX event. picoquic's thread checks are compiled out: a cross-thread call is a
  silent race. `stop()` and `__dealloc__` act only after the join.
- asyncio never dereferences a cnx; accessors read snapshots the worker sends.
- Every asyncio RX reader is registered through `asyncio/_rxwatch.py` (`set_reader`/`clear_reader`):
  one owner per transport, removals by others refused, fd-number reuse detected. Its timer drains
  a ring that held events through two checks without a drain and logs a "rx wake lost" report:
  `wake_trace()` (notify flips, drains, clears, ages in ms), wake counters, the reader history,
  whether the eventfd was readable and which callback the loop held. The watch holds its owner
  weakly; `release()` removes the reader before aiopquic stops a transport.
- Several contexts (workers) share nothing but read-only keys and the port. Each ring keeps one
  producer and one consumer. The CC table is registered once per process: workers read it.
- asyncio alone produces `tx_event_ring`, each `sc->tx` and each datagram ring, and alone consumes
  `rx_event_ring` and `sc->rx`. Stream bytes never ride the event rings: TX posts MARK_ACTIVE and
  the worker pulls `sc->tx`; RX fills `sc->rx`. A full RX event ring spills to an order-preserving
  overflow. A full TX ring is `BufferError` or a return of 1.
- The worker never blocks, writes stderr only behind env flags read once, and uses picoquic's
  public API only. RESET_STREAM goes only where we send, STOP_SENDING only where we receive.
- An event that borrows an `sc`, link or ring is queued before the event that releases it: FIFO
  order on the TX ring is the lifetime guarantee. Datagram rings are refcounted (the Python object,
  the worker's cnx table, a WT session); a MARK holds no reference, so Python's release is a TX
  event (`DGRAM_RING_RELEASE`) handled behind every MARK queued before it.
- `aiopquic_stream_ctx_t` starts with the stream's reference; `aiopquic_stream_ctx_destroy()` is
  the unref and the last frees. Never free on our own FIN: picoquic calls back with the `sc` until
  `stream_released`. Every raw-QUIC event carrying an `sc` holds a reference while queued (RX data,
  FIN, reset, stop-sending; TX reset, stop-sending, mark-active, flow-control): push through
  `aiopquic_rx_push_sc` / `aiopquic_tx_push_sc`, and release on every consume or drop path.
- `picoquic_close_ex` borrows its reason: `ctx->close_reasons` holds it until the cnx's close or
  stateless-reset callback (not application close).
- picoquic may free a cnx any time after its close callback, and a new cnx can get its address. Ring
  entries, `DestSet` entries and Python's `cnx_ptr` hold a handle instead (`aiopquic_cnx_handle()`:
  a serial and a slot, found by cnx address in the table's index). `aiopquic_cnx_resolve()` turns it into the
  live cnx before any TX event that names one, or drops the event. picoquic's deletion callback
  frees the slot: a close callback is not a deletion, and h3zero can own the cnx's callback. WT TX events carry a session and test
  `s->cnx` instead; ring releases bypass the guard (the handle is only a table key).
- picoquic refuses a reliable size past what it has sent, so a reset with one still in `sc->tx` is
  held on `ctx->deferred_resets` and sent after the send pass that clears it; sends stop at the
  size. A cnx's held resets are dropped in its close callback, or by a once-a-second sweep.
- Cython does not None-check typed `cdef` attributes, and `tp_clear` can clear them before
  `__dealloc__`: check first. New `aiopquic_ctx_t` fields go at the tail.

## picoquic patches

`build.sh --native` applies `patches/*.patch` in name order and stamps the set it applied in
`third_party/picoquic/.aiopquic-patches`. When the set, the submodule commit or the patched files
change, the files the patches touch are restored to the submodule's HEAD and the whole set applied
again, so a patch may rewrite an earlier one's lines; uncommitted edits to those files are lost
(the restored files are listed). A patch that reverse-applies is in upstream and skipped; one that
does neither stops the build: drop or regenerate it.

| Patch | What it does | Fate |
|---|---|---|
| `picoquic-wt-connect-protocol` | CONNECT `:protocol` is chosen per connection (`h3_ctx->wt_connect_protocol`), default `webtransport`: upstream sends `webtransport-h3` once the server advertises SETTINGS_WT_ENABLED, which upstream moxygen refuses with 400 | Temporary: remove once upstream moxygen accepts `webtransport-h3` |
| `picoquic-wt-connect-lenient` | A client sends CONNECT once the server's SETTINGS arrive, dropping vetoes deployed relays fail; `AIOPQUIC_WT_STRICT_CONNECT=1` restores the gate | Local |
| `picoquic-cnx-deleted-callback` | A callback when picoquic deletes a connection (`picoquic_set_cnx_deleted_callback()`), after its close callback and whoever deletes it; aiopquic frees the connection's handle there (upstream #2474) | Merged upstream: drop at the next sync |
| `picoquic-ack-only-loss-uncounted` | A lost packet counts as a loss and reaches congestion control only if the peer must ACK it; ACK-only packets the peer acknowledged late were counted, so a side that only receives reported loss on a clean path | Same change upstream after our pin (34e09bcf, 738bbc43, 25237ab6): drop at the next sync |
| `picoquic-alpn-null-guard` | negotiated-ALPN lookup tolerates a NULL cnx | Upstream candidate |
| `picoquic-batch-wake` | A send call that sent packets wakes the connection at once: later packets of a GSO batch take a fast path that sets no loss or PTO timer, so a lost tail waited for the idle timeout | Upstream candidate |
| `picoquic-gso-send-limit` | The packet loop's send buffer is 65,507 bytes, the largest UDP payload the kernel accepts in one GSO send; a larger batch was refused and lost whole | Upstream caps the batch instead (#2512): drop at the next sync |
| `picoquic-max-packet-size-option` | `PICOQUIC_MAX_PACKET_SIZE` can be set at build time and sizes the packet loop's receive buffers; the initial and minimum congestion windows and the undecrypted-packet limit stay as at 1536 | Upstream candidate |
| `picoquic-path-response-each` | Every PATH_CHALLENGE gets a PATH_RESPONSE (RFC 9000 §8.2.2); a second challenge before the next send overwrote the first | Upstream candidate |
| `picoquic-h3zero-null-file-guard` | h3zero's client skips `fwrite` on a NULL `FILE*` | Same guard in upstream #2504 (open): drop at the first sync after it merges |
| `picoquic-h3zero-stream-release` | h3zero keeps a stream linked to its context until the stream closes, and frees the context when the peer resets the stream; contexts of refused, reset and CONNECT streams stayed until the connection closed (upstream #2410, #2458) | Merged upstream: drop at the next sync |
| `picoquic-h3zero-wt-connect-fin` | A FIN on CONNECT reaches the server application, also without data, and goes with the packet's last DATA frame (upstream #2459) | Merged upstream: drop at the next sync |
| `picoquic-reliable-reset-data` | The bytes a RESET_STREAM_AT guarantees reach the application before the reset; when the reset arrived first, picoquic dropped the chunk that completed them | Merged upstream (#2437, #2439): drop at the next sync |
| `picoquic-reset-at-ack-delete` | The ack of a RESET_STREAM_AT retires a stream we only sent on; picoquic gated it on the receive-side `consumed_offset`, so the stream stayed until the connection closed | Local |
| `picoquic-reset-data-credit` | A reset stream's bytes that never arrived count as received for MAX_DATA, up to its final size; picoquic never gave their credit back, so the connection could send no more once 3/4 of the window was lost | Merged upstream (#2435): drop at the next sync |
| `picoquic-reset-stream-credit` | A peer's reset stream returns its stream credit once what the reset guarantees is read; picoquic waited for the final size, so lost bytes kept the credit until the connection could open no more streams | Merged upstream: drop at the next sync |
| `picoquic-h3-frame-memory-cap` | A WebTransport peer holds at most 1 MiB of partly received HTTP/3 frames per connection, then H3_EXCESSIVE_LOAD; a reset frees its partial frame (upstream #2418) | Merged upstream: drop at the next sync |
| `picoquic-reset-stream-final-size` | Final size checks of RFC 9000 §4.5 on resets, data and FIN close with FINAL_SIZE_ERROR (upstream #2412) | Merged upstream: drop at the next sync |
| `picoquic-reset-stream-reliable-fin` | A stream whose FIN arrived and whose RESET_STREAM_AT keeps every byte ends with its data and FIN (upstream #2440) | Merged upstream: drop at the next sync |
| `picoquic-reset-stream-reliable-size` | A RESET_STREAM_AT whose reliable size exceeds its final size closes with FRAME_ENCODING_ERROR instead of holding the stream and its credit (upstream #2443) | Merged upstream: drop at the next sync |
| `picoquic-reset-stream-signal-order` | No data or FIN of a stream reaches the application after its reset; a FIN after a reset lets it close (upstream #2444) | Merged upstream: drop at the next sync |
| `picoquic-retired-cnxid-repeat` | A repeated NEW_CONNECTION_ID for a retired ID is ignored, and the ack of an old RETIRE_CONNECTION_ID removes only a retired ID; a path could keep an ID already freed (upstream #2509) | Merged upstream: drop at the next sync |
| `picoquic-stale-repeat` | Lost data that no longer needs repeating does not end the send round before a ready stream is served; picoquic stopped there with no wake set, so the stream waited for the next event | Local |
| `picoquic-stop-sending-error-getter` | `picoquic_get_remote_stop_sending_error()` returns the code of a received STOP_SENDING | Local |

## Known traps

- picoquic's `bbr` (v3) freezes cwnd below ~128 µs RTT: loopback, the one place not to use it.
  `newreno` or `cubic` give clean loopback timing; loss-based CCs collapse on the GIL-induced loss
  blips of a loaded host.
- `connect_webtransport()` / `serve_webtransport()` without `configuration=` run picoquic's
  defaults, not `QuicConfiguration`'s.
- The key-exchange order is process-wide: the last `start()` wins. ML-KEM shares need OpenSSL 3.5.
- Servers bind the IPv4 and IPv6 wildcards, or IPv4 only on a host without usable IPv6 (with a
  warning unless it has none); `QuicConfiguration.ip_family` pins one family.
  The `host` of `serve`, `serve_dispatch` and `serve_webtransport` narrows that: `None`, `""` or
  `"::"` keep the wildcards, `"0.0.0.0"` is the IPv4 wildcard only, an IP literal binds just that
  address, and a hostname at most one address per family. A server returns with its sockets bound;
  a bind failure, such as a port in use in either family, raises `OSError`.
  Clients take IPv4 or IPv6 literals and prefer a name's IPv4 address; one that cannot bind its
  local port raises `OSError`.
  `QuicConfiguration.pmtud="delayed"` keeps a mostly-receiving client from probing.
- Packets start at 1252 bytes of UDP payload (IPv4; 1232 IPv6) and grow only when an MTU probe is
  acked. `pmtud="basic"` (default) probes only when nothing else is ready to send, so a sender that
  always has data can keep 1252; `"required"` probes ahead of data after the handshake.
  `path_quality()["send_mtu"]` is the size; `send_mtu_changes` (last at `send_mtu_changed_us`)
  counts changes seen from one `path_quality()` snapshot to the next, so changes that undo each
  other between two reads are not seen. Nothing is added on the send path.
- `QuicConfiguration.mtu_max` is the largest IP packet, headers included (UDP payload 28 bytes less on
  IPv4, 48 on IPv6), and must be set on both ends: a peer sends no more than the size it was told,
  1440 bytes when unset. On a path that drops the larger probes, packets settle at 1400 bytes.
  `max_datagram_payload()` stays at most 1200.
- `path_quality()["packets_sent"]` and `["packets_received"]` count the whole connection, all paths
  and packet types: datagrams prepared for sending (packets coalesced in one datagram count once)
  and QUIC packets received and accepted, so a peer's received runs ahead of sent by the
  handshake's coalesced packets: compare deltas taken after it. `sent` is the next packet number,
  not a count.
- `max_stream_data` (16 MiB) is both the advertised window and the per-stream RX ring.
- A stalled consumer back-pressures the peer to silence and the connection idles out; set
  `keep_alive_interval`. On a closed raw connection `send_stream_data()` silently does nothing;
  check `quic.closed`.
- qlog writes an event for every packet: it costs a large share of multi-Gbps throughput.
- macOS: no GSO; `AIOPQUIC_SEND_LENGTH_MAX` above `net.inet.udp.maxdgram` fails with EMSGSIZE.
