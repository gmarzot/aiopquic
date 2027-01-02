# Changelog

## v0.8.1 (unreleased)

- picoquic updated to upstream master e884bb3f (1.1.55.0); 17 of the 30 local patches are gone, upstream has those fixes.
- On Linux servers and single-socket clients the kernel hands over trains of received packets in one read (UDP_GRO); `AIOPQUIC_GSO=0` turns it off along with GSO.
- `max_datagram_payload()` counts the DATAGRAM frame's type and length against a peer limit below 1,203 bytes: a payload of exactly the old value made a frame over the limit.
- An HTTP/3 or WebTransport peer that closes its control or QPACK stream ends the connection with H3_CLOSED_CRITICAL_STREAM (RFC 9114, 6.2.1); it was ignored.
- The server validates a client's new address again when a short outage lost the first path challenges; the address stayed under the 3x sending limit for the rest of the connection.
- ACK_FREQUENCY from a server that did not send `min_ack_delay` is accepted; the client closed the connection.

## v0.8.0

### Breaking changes

- A server `QuicConfiguration` no longer ignores `verify_mode`: `CERT_REQUIRED` and `CERT_OPTIONAL` raise `ValueError` without `cafile`; with it, `CERT_REQUIRED` refuses a client that presents no certificate, `CERT_OPTIONAL` admits it.
- `load_cert_chain(certfile)` without `keyfile` reads the key from `certfile`; it left the key unset.
- `TransportContext.start()` loads a certificate and key with Python's `ssl` first: a pair its OpenSSL refuses (a key or signature too weak for its security level, an unsupported key type) fails `start()`. An encrypted key, which is not supported, prompts for its passphrase.
- A `TransportContext` whose `start()` failed to bind is stopped for good: a later `start()` raises `RuntimeError`, so retry with a new one.
- `TransportContext.start()` takes `client_sockets` before `congestion_control_options`: pass both by keyword.
- `max_data` is now a fixed connection window (picoquic_set_max_data_control) instead of growing with the congestion window, which bounds out-of-order fragment memory at about 6x `max_data` (picoquic #2333). Inbound per connection is capped at about `max_data` per RTT.
- Fix: `TransportContext.stop()` closes the wake fd (an eventfd; a pipe on macOS), so a stopped context no longer holds it while referenced; `eventfd` is -1 afterwards and `start()` raises. aiopquic removes the loop's reader before any stop it makes, and a `serve()` handle dropped without `close()` is released once its event loop closes.
- The sdist no longer carries liburing. The experimental `AIOPQUIC_IO_URING=1` build needs a git checkout.

### New

**Fanout**

- `TransportContext.fanout(dests, data, end_stream)` writes one object to every stream in a `DestSet` (raw QUIC and WebTransport, one transport) in one call: all or nothing per destination, `(index, FANOUT_*)` refusals, a rotated start, and one TX event and at most one worker wake per call, so a `DestSet` may hold more streams than the TX event ring has entries (`counters['mark_batch_processed']`). `fanout_datagram()` does the same for datagrams. `DestSet.add(conn, stream_id)` / `add_datagram(conn)` take a `QuicConnection` or `WebTransportSession`, whose read-only `transport` is the `TransportContext` a set is bound to. An index names one add: `remove()` with a stale one returns False. `fanout()` refuses a stream another writer FIN'd with `FANOUT_GONE`; `aiopquic.fanout` exports `DestSet` and the `FANOUT_*` codes.
- Provisional: `TransportContext.fanout_open(conns, data, end_stream, priority=, chain=, order=, on_created=)` opens a new uni stream on each `QuicConnection` or `WebTransportSession` of one transport and writes the same bytes, priority and chain to each in one call: all or nothing per connection, `(i, FANOUT_*)` refusals, a rotated start, and one TX event for the raw QUIC streams. `TransportContext` properties `fanout_open_calls`, `fanout_open_writes` and `fanout_open_refusals` count them.
- Fanout: the `aiopquic.fanout` API (`DestSet`, `fanout()`, `fanout_datagram()`, the `FANOUT_*` codes and their semantics) is stable for 0.8.x.

**Stream chains**

- Stream chains order the streams of one flow without starving the others. Within a priority level picoquic either sends streams in stream-id order, where one track's backlog holds back every other track (audio behind video), or round-robin, where a track's old and new groups split the bandwidth and a late group delays the ones after it. A chain sends its own streams one at a time, in order, and takes one round-robin turn among the other streams of its level. On stock picoquic: `set_stream_chain(stream_id, chain, order)` on `QuicConnection` and `WebTransportSession`, and `chain=`/`order=` on `send_stream_data`, `send_stream_data_drained` and `create_stream`, send a chain's streams one at a time by (order, stream id) while the chain shares its priority level with other streams, e.g. one chain per track with the group as order. Only a chain's lowest stream with data is active; the next takes over when it drains, ends or resets, and keeps the chain's round-robin turn; a stream beyond the peer's stream limit does not hold the streams that can send. `counters` gains `set_chain_applied`, `set_chain_rejected`, `set_chain_last_err`, `chain_holds`, `chain_promotes`, `chain_preempts` and `chain_drops`.

**Scaling**

- `serve`, `serve_dispatch`, `serve_webtransport`: `workers=N` (Linux) runs N picoquic contexts on one port; they share the reset seed and ticket key. A connection stays on its worker when the client's address changes (NAT rebinding, migration): workers issue connection IDs that a socket filter on the port maps to them.
- `QuicClientEngine`: raw QUIC client connections can share one network thread via `connect(engine=)`, as WebTransport sessions already could with `transport=`. `QuicClientEngine(sockets=N)`, or `TransportContext.start(client_sockets=N)`, sends from N sockets (Linux), so a relay hashing source ports to worker threads spreads them. `QuicConfiguration.session_ticket_file` works as on a standalone client.
- `QuicConfiguration.batching` (off by default): when pacing holds a connection back, picoquic sends up to 10 packets together instead of one or two, so fewer sends per packet.

**WebTransport**

- `WebTransportSession.create_stream()` takes `initial`, `end_stream` and `priority`: the stream's first bytes, FIN and priority travel with the create, so the stream header and the first data leave in one send instead of two. Until the reply, the initial bytes count against the session's `tx_max_queued_bytes`.
- WebTransport: `create_stream_nowait(..., on_created=)` submits a create without waiting for the stream id, bidirectional by default as `create_stream()` is, and returns False with nothing submitted when it would have to wait (session TX budget, full TX event ring, streams being retired). The reply passes the id, or 0 for a refused create, to `on_created`.
- WebTransport: `WebTransportSession.queue_new_streams` (default True) queues a `WebTransportNewStream` for `events()` per peer-opened stream; a subclass that never reads `events()` sets it False, so the queue no longer grows by one event per stream for the session's life.
- `stream_released(stream_id)` on `QuicConnection` and `WebTransportSession`: True once a stream this endpoint opened has nothing left to reset, i.e. the peer acknowledged its data and FIN or its reset (on WebTransport, also once either side reset or stopped it), or the connection or session closed.
- WebTransport: `create_stream()` raises `TimeoutError` at its timeout while the TX event ring stays full, instead of retrying past it; the timeout starts once the create is admitted (queued-byte budget and stream retirement are not counted). An `on_created` callback that raises is logged, so session close still fails the other pending creates and wakes parked writers.

**TLS and peer information**

- Mutual TLS: a server with `verify_mode` `CERT_REQUIRED` or `CERT_OPTIONAL` and `cafile` asks clients for a certificate and checks it; a client presents `load_cert_chain()`, over WebTransport too; `peer_certificate()` on `QuicConnection` and `WebTransportSession` returns the verified one. `load_cert_chain(password=)` raises `NotImplementedError` instead of ignoring the password.
- A server reads what its client sent, also after the connection closes: `QuicConnection.sni` and `.offered_alpns`; `WebTransportSession.sni`, `.authority`, `.path`, `.origin` and `.offered_protocols`. Unverified peer input, cut at fixed lengths. These, and `transport` on both classes, are read-only properties: a subclass can no longer assign those names.

**Sending and backpressure**

- `send_stream_data()` raises `StreamRingFull`, a `BufferError` from `aiopquic.exceptions`, when the stream's own ring is full. `send_stream_data_drained()` then awaits that stream's drain event alone, or on any other `BufferError` the TX event ring's, without a task per wait, and a stream wake that frees less than the write needs re-arms without retrying the send.
- `send_stream_data_drained()` parked on a full stream ring is woken once its write fits or the ring empties, not at every pull from the ring: a writer that keeps the ring full is woken once or twice per write instead of up to once a packet. Other wakes (`set_tx_data_drain_pending()`, a plain `send_stream_data()` that found the ring full) still fire on the next pull.
- `QuicConnection.send_stream_data` and `send_stream_data_drained` take `priority=`, applied with a stream's first write in one TX event.
- `parse_object_subgroup_vi64` raises `LengthFieldError` (an `OverflowError`, in `aiopquic.exceptions` and `aiopquic.streamchain`) naming the field, value, bound and chain offset when a block, KVP value or payload length exceeds what a stream can carry (2^62-1), instead of failing its `Py_ssize_t` conversion; a KVP value past its block raises it in both codecs.
- Experimental: `set_congestion_control_algorithm(name, options=None)` on `QuicConnection` and `WebTransportSession` switches one connection's congestion control mid-connection; the new algorithm starts seeded with each path's previous window.

**Observability**

- `path_quality()` reports `packets_sent` and `packets_received`, the connection's counts of packets sent and received; `sent` stays the next packet number.
- `path_quality()` reports the packet size in use (`send_mtu`), the last MTU probe size lost, whether a probe is in flight, and a count of size changes seen between snapshots (`send_mtu_changes`, last at `send_mtu_changed_us`); `QuicConfiguration.pmtud` accepts `"required"`, which probes ahead of data after the handshake. Defaults are unchanged.
- `path_quality()` reports `time_us`, the worker's time when its values were taken. A read returns the values of the last refresh, whoever asked for it, so a rate is a counter delta over the `time_us` delta.
- `path_quality()` gains `cc_state` and `cc_param`, the congestion controller's own report: for bbr its state, substate flags and model bandwidth; for cubic its state and W_max.
- `TransportContext.counters` gains `loop_late_checks` and `loop_late_us`: how overdue the next connection's wake was before each wait, the network thread falling behind its own schedule.
- `counters` gains `cc_applied`, `cc_applied_cwin` and `cc_applied_min_cwin`: congestion-control switches applied, path 0's window as the last one left it, and its lowest in the RTTs after (`cc_watching` while still watched).
- `counters['prepare_to_send_pulled_bytes']`, also `TransportContext.worker_prepare_to_send_pulled_bytes`, counts WebTransport stream bytes too (raw QUIC only before).
- A process that runs an older OpenSSL than aiopquic was built with logs a warning at the first `start()`: a source build under a system Python often shares the system's 3.0. `aiopquic.versions` reports the OpenSSL really in use.
- A peer's RESET_STREAM is logged at DEBUG, not WARNING; the application still gets `StreamReset` with the error code.

### Performance

- Linux builds, wheels included, compile and link the extension so that calls between its own functions are direct and can be inlined (`-fno-semantic-interposition`, `-Wl,-Bsymbolic-functions`). The wheels had them go through the PLT: raw QUIC loopback throughput on one Intel host was 28 % under a source build linked by Ubuntu's Python.
- x86_64 keeps fusion AES-GCM: `patches/picoquic-fusion-aes-gcm.patch` restores what picoquic #2326 removed, and x86_64 wheels now carry it too (picotls gates it on AES-NI, PCLMULQDQ and AVX2 at run time). Elsewhere AES-GCM comes from the linked OpenSSL; `build.sh` warns below 3.5.
- A stream write posts a TX event only when picoquic has parked the stream, and a TX event checks its connection's liveness in O(1) instead of walking every connection, so the network thread's cost per event no longer grows with the connection count. New counters: `tx_mark_active_skipped`, `tx_park_kept_active`, `live_cnxs`.
- Linux: when a send is due now, the network thread checks for received packets with one zero-timeout `ppoll()` that reads only the ready sockets, instead of reading the wake pipe and every socket.
- The `tx_max_queued_bytes` gate sums a connection's stream rings in one native call (`TransportContext.tx_data_backlog()`) instead of one call per stream: a new stream on a process whose queued bytes are over the cap, for example a relay with slow viewers, costs less on the event loop. Same decisions.
- picoquic: connection wake times use a red-black tree (#2347), stream receive caches its first buffered segment (#2349), and packet setup no longer clears the payload buffer (#2327).
- The TX event ring's drain signal, armed with no TX event behind it, fires before the network thread waits, so a datagram or fanout mark owed while that thread was running no longer waits for unrelated traffic.

### Fixes

**Streams and resets**

- Fix: once a peer's reset of a stream reaches the application, no data or FIN of that stream follows it, and a FIN that arrives after the reset lets the stream close (picoquic #2444).
- Fix: a RESET_STREAM_AT whose reliable size exceeds its final size closes the connection with FRAME_ENCODING_ERROR instead of leaving the stream open, holding its stream credit (picoquic #2443).
- Fix: a stream whose FIN arrived and whose RESET_STREAM_AT keeps every byte ends with its data and FIN, not a reset (picoquic #2440).
- A reset below the bytes already received, data past a reset's final size, a FIN that differs from it, and a FIN below the bytes already received close the connection with FINAL_SIZE_ERROR (RFC 9000 §4.5) (picoquic #2412).
- Fix: bytes of a stream the peer reset that never arrived return their connection flow control credit (MAX_DATA); each kept it, until the peer could send no more. `bytes_received` includes them.
- Fix: a stream the peer resets after some of its bytes were lost returns its stream credit (MAX_STREAMS); each kept it, until the peer could open no more streams.
- Fix: on raw QUIC, a stream reset here or stopped by the peer (STOP_SENDING) wakes a writer waiting for room on it at once, and its queued bytes leave the TX budget (`tx_data_ring_used()` reads 0); later writes raise `ConnectionError`, as on WebTransport. Before, both waited until picoquic retired the stream. A writer in `send_stream_data_drained()` woken because the stream was retired also raises `ConnectionError` instead of returning.
- Fix: a stream with data to send no longer waits for the next event, up to the idle timeout, because a lost packet of a deleted or reset stream was queued ahead of it.
- Fix: the bytes a RESET_STREAM_AT guarantees are delivered, before the reset, also when the reset arrives first; a chunk of them was dropped, which could leave a gap before later bytes.
- Fix: raw QUIC bytes or a FIN written to a stream that picoquic has already retired are dropped and the stream released again. They stayed in the connection's TX backlog until it closed, where more than `tx_max_queued_bytes` of them held back every new stream.

**WebTransport and HTTP/3**

- Fix: `WebTransportSession.events()` yields the events still queued when the session closes and ends with `WebTransportSessionClosed`; a consumer busy at that moment missed them.
- Fix: an HTTP/3 or WebTransport server frees what it holds for a stream once the peer resets it or its session is unknown; it kept them, request headers included, until the connection closed.
- Fix: a client that ends its WebTransport CONNECT stream with a FIN alone ends the session, and once a session has ended, from either side, its connection can open another; the server answered with 501.
- Fix: a WebTransport session released after h3zero freed its CONNECT stream no longer leaves a peer stream that had delivered only its header pointing at the freed session; a later reset or data on that stream read freed memory. The stream is now ended with WT_SESSION_GONE, as when CONNECT is still there.
- Fix: a WebTransport server no longer keeps sessions after they end: it held every session it closed itself, and about 100 bytes for each one a client closed, until the server stopped.
- WebTransport: a peer can hold at most 1 MiB of partly received HTTP/3 frames per connection; past that the connection closes with H3_EXCESSIVE_LOAD. A stream reset frees its partial frame (picoquic #2418).
- Fix: h3zero parses an HTTP/3 frame type split across packets (picoquic #2363). A peer that sent a WebTransport stream's first byte on its own had the stream misread or the connection closed with H3_FRAME_UNEXPECTED, and a split reserved frame type after HEADERS dropped the DATA frame that followed.
- A datagram whose ready signal a full TX event ring refused is re-signalled when that ring drains (raw QUIC and WebTransport), instead of waiting for the next datagram send.

**Connections and servers**

- Fix: a peer that repeats NEW_CONNECTION_ID for a connection ID already retired no longer makes the connection use freed memory.
- Fix: writes, closes and other calls still queued for a closed connection no longer reach a later connection that got its memory address, which sent it another connection's bytes or corrupted the heap (`fanout()` under connection churn). `cnx_ptr` is now an opaque handle, unique in the process, not an address.
- Fix: `connect()` no longer waits forever when the local port picked for it is in use on IPv6, and a server on all addresses no longer comes up without a worker for the same reason: another port is tried, and `OSError` raised if none is free. `connect()` from a `local_port` in use raises it too.
- Fix: a server on a port that is already in use fails to start with `OSError`, also when it listens on all addresses. If the port is taken only on IPv6 it no longer starts with IPv4 alone; `ip_family=AF_INET` or host `"0.0.0.0"` asks for IPv4 only.
- `QuicEngine.close()` (a server, or a `QuicClientEngine`) gives every open connection's protocol a local `ConnectionTerminated`, so `wait_closed()` returns; dials still waiting for a connection fail.
- Fix: an RX wake still routes at most 256 events that carry work, but teardown entries that only release a stream context (STREAM_DESTROY, WebTransport stream destroy and link release, and data notifications whose bytes were already taken) no longer count against it, up to 8,192 entries a wake, so stream release keeps pace with a busy event loop. `drain_rx()` and `drain_rx_callback()` take `max_entries`. A raw QUIC stream that never waits on its TX ring no longer keeps a drain `asyncio.Event` until it is retired, and the `tx_max_queued_bytes` gate skips FINed streams whose ring is empty.
- Fix: qlog (`qlog_dir` or `AIOPQUIC_QLOG_DIR`) records every packet of a connection; it stopped after the first 100 sent.

**Loss detection and congestion control**

- Fix: the side of a connection that only receives no longer reports loss on a path without any (`path_quality()['lost']`, about 19 a second on a 20 Mb/s upload) nor passes it to congestion control: ACK-only packets the peer acknowledges late are not counted as lost.
- Fix, loss detection: a path that has shown packet reordering no longer declares a packet lost on the 3-packet threshold while the gap is within the largest reordering seen; picoquic's time threshold (about 30 ms) decides instead. Browser viewers behind reordering home paths took ~5 spurious losses a second, which held BBR's window near 100 KB.
- Fix, Cubic: a spurious-loss undo no longer sets cwin from the cubic curve over all the time since the last recovery, which grew cwin past 1e13 bytes on long low-loss sessions and left them unpaced.
- Fix: BBR's `inflight_hi` starts unset, so a viewer that leaves Startup while application-limited is no longer capped below BDP (picoquic #2354). In a local fan-out overload, peak viewers rose from about 350 to 500, and backlog drains instead of staying stuck.
- picoquic 36e1418c: the lost-feedback signal no longer drops BBR's or C4's window on an app-limited path (#2337).
- Fix: a GSO send never exceeds the largest UDP payload the kernel accepts (65,507 bytes); at some packet sizes the kernel refused full batches and every packet in them was lost.

### picoquic and packaging

- picoquic 27cd40d9: BBR detects cwin-limited sending correctly (picoquic #2407), amplification limits apply per address tuple (#2366), qlog follows the current qlog drafts (#2388), and c4 seeded with a window retreats to a quarter of the seed on a congestion signal while resuming (#2414, #2416).
- Patch on picoquic: a callback when a connection is deleted (picoquic #2474).
- picoquic's mTLS Ed25519 test certificates, expired 2026-12-12, are renewed to 2046 (upstream f6d15961), so the picoquic self-test `client_auth_25519` passes again. Test files only.
- Wheels include `THIRD_PARTY_NOTICES.md`: the credits and licenses of picoquic, picotls, OpenSSL and the other code inside them.

### Known issues

- Cubic on a path with packet loss gives less throughput and a higher p99 latency than 0.7.x, since picoquic e0e540dc. BBR is not affected.

## v0.7.1

- picoquic: a crafted version-upgrade request no longer hangs the network thread (picoquic #2331, fix
  #2332 carried as a patch).

## v0.7.0

- No changes since 0.7.0rc3.

## v0.7.0rc3

- macOS wheels are built on macOS 15 and need macOS 15.0+ (GitHub retires its macOS 14 runners);
  macOS 14 installs from the sdist.
- picoquic 3012b39c (1.1.54.0), picotls e446233b: fixes QUIC v2 compatible version negotiation and
  multipath ACKs; picotls brings its audit fixes and Brotli off by default. `picoquic_get_remote_error_reason()`
  is upstream, so its patch is gone.
- A handshake ended by our side (e.g. a timeout) raises `ConnectionError` naming the local cause.
- `QuicConfiguration.congestion_control_options` passes an option string to the congestion
  controller, e.g. `"Q0.02"` for bbr's send quantum.
- `ConnectionTerminated` and `WebTransportSessionClosed` add `local_error` and `local_reason`: a close the
  stack made itself (idle timeout, a protocol error it raised) carries picoquic's code and its name;
  `error_code` stays 0.
- Connection closes log at DEBUG (were WARNING for a nonzero code); the application gets them as
  `ConnectionTerminated`.
- A send wakes the network thread only when it may be asleep: raw QUIC and WebTransport no longer
  make a wake syscall per write while the thread runs (WT made one on every write).
- `TransportContext.set_max_connections(n)` lowers the connection limit while the server runs; new
  connections past it are refused at once with CONNECTION_REFUSED, existing ones are kept.
- `counters["tx_wake_lost"]` counts TX events found queued after a sleep no producer woke; it stays 0
  unless a wake was lost.
- `ConnectionTerminated.frame_type` is None for the peer's application close and 0 for a transport
  close (CONNECTION_REFUSED, idle timeout); `reason_phrase` is the peer's reason phrase.
- `QuicConnection.close(error_code, reason_phrase=...)` sends the reason phrase (up to 512 bytes).
- `WebTransportSessionClosed` adds `connection_closed` and `frame_type`; a session ended by its QUIC
  connection's close carries that close's reason.
- Fix: a peer's application close produced two `ConnectionTerminated` events, the second with code 0;
  it produces one.

## v0.7.0rc2

- Dev builds after a pre-release tag report the next pre-release's dev version (`0.7.0rc3.devN`
  after rc2), so source builds satisfy an `aiopquic>=0.7.0rc2` floor.
- `reset_stream(..., reliable_size=N)` on `QuicConnection` and `WebTransportSession` sends
  RESET_STREAM_AT, so the first N bytes (a MoQT stream header) still arrive; raw QUIC now
  advertises it (`QuicConfiguration.reset_stream_at`), and `reset_stream_at_negotiated()` says so.
- WebTransport `create_stream`: a cancelled or timed-out create no longer hands its stream to the
  next caller (the stream is reset), and a full TX event ring waits for room instead of raising.
- Cancelling a backpressured `send_stream_data_drained` no longer leaves two waiter tasks behind.
- WebTransport: a stream's inbox is freed once its reader takes the FIN or reset, not at session close.
- `send_datagram_frame` raises `ValueError` on an empty payload, which wedged every later datagram.
- `connect` and `connect_webtransport` resolve host names without blocking the event loop.
- Raw QUIC: the `tx_max_queued_bytes` gate counts the connection's own queued bytes, so a peer that
  stops reading no longer parks new streams on every other connection in the process.
- `WebTransportSession.max_datagram_payload()`: the connection's datagram ceiling less h3's
  stream-ID prefix. `send_datagram_frame` raises `ValueError` above it; such a payload was accepted,
  never sent, and held back every later datagram on the session.

## v0.7.0rc1

- `set_datagram_priority(p)` on `QuicConnection` and `WebTransportSession`, and
  `set_default_datagram_priority(p)`: datagrams' send priority against streams (picoquic default 9).
- RX: a wake is no longer lost when a late notify lands between the consumer clearing its pending
  flag and reading the wake fd (RX stalled until the safety net); the safety net checks every 25 ms.
- picoquic, Linux: the packet loop sleeps with `ppoll()` until the next paced send instead of spinning
  on non-blocking receives when it is under 1 ms away; the network thread runs with 1 µs timer slack.
- The Cython extensions compile with `-O3` even when `CFLAGS` is set in the environment.
- The default congestion control is `"bbr"` (v3), was `"bbr1"`.
- RX: a reader that misses its wake is drained within 0.45 s and logged with the wake-protocol
  trace (`TransportContext.wake_trace()`), the reader history and the fd's state; RX readers have
  one owner per transport.
- Servers now bind the given host (0.6.x ignored it); pass `"::"` or `None` for all interfaces.
  For `serve`, `serve_dispatch` and `serve_webtransport`, an IP literal binds only that address,
  `"0.0.0.0"` only IPv4, a hostname at most one address per family.
- WebTransport client: when a server that advertised SETTINGS_WT_ENABLED refuses the
  `webtransport` CONNECT, it retries once with `webtransport-h3` on the same connection (xquic).
- `connect_webtransport(connect_protocol=)`: send only `"webtransport"` or `"webtransport-h3"`.
- picoquic 70b5fd5: Linux receive batches with `recvmmsg` and fewer `poll()` calls; one WebTransport
  session per connection is enforced; `reset_stream_at` under both codepoints is now upstream.

## v0.6.1

- Fix: a server created a second, empty connection and protocol for the close that picoquic reports
  after a peer's application close.

## v0.6.0

- No changes since 0.6.0rc1.

## v0.6.0rc1

- `serve(..., retry=True)`: Retry for every new connection.
- `QuicConfiguration.cipher_suite`, `key_update_interval` and `supported_versions` (QUIC v2 by
  compatible version negotiation).
- `QuicConfiguration.session_ticket_file`: session resumption and 0-RTT;
  `HandshakeCompleted.session_resumed` is set.
- `connect(wait_connected=False)` waits for the connection to exist, so writes before the handshake
  are sent (as 0-RTT with a ticket).
- IPv6: servers bind both families when available; clients connect to IPv6 addresses (raw QUIC and
  WebTransport). When `[::]:port` cannot bind, the server logs a warning and serves IPv4 only.
- `QuicConfiguration.ip_family`: `socket.AF_INET` or `AF_INET6` only; None binds both.
- `QuicConfiguration.pmtud`: picoquic's path MTU discovery policy, `"basic"` (default), `"delayed"`
  or `"blocked"`.
- `serve_webtransport(web_folder=)` serves files to HTTP/3 GET requests.
- `qns/`: retry, chacha20, keyupdate, v2, resumption, zerortt, http3 and ipv6 Interop Runner cases.

## v0.5.2

- Fix: an RX event pushed to the overflow while asyncio drained the ring could consume the
  wake and leave asyncio asleep with events queued; the drain re-arms while the overflow holds any.
- Counters `rx_notify_pending_now`, `rx_overflow_depth_now` and `loop_callbacks` (worker loop).

## v0.5.1

- `QuicConfiguration.max_connections` (default 256): most connections a transport holds at once;
  a server refuses new ones past it with CONNECTION_REFUSED.

## v0.5.0

- `qns/` Interop Runner images are published to GHCR from each release's PyPI wheel.
- Fix: a server or WebTransport handler that resets, stops or writes a raw QUIC stream retired
  later in the same drained batch no longer touches its freed stream context; `drain_rx()`
  holds the batch's references until `release_batch()`.
- Fix: a raw QUIC stream whose context a reset or stop-sending detached no longer leaks the
  second context its later data arrives on; `STREAM_DESTROY` names the context it retires.
- Fix: a WebTransport `events()` reader ends when its session is closed locally, and
  `receive_stream_data()` called after the close yields `WT_SESSION_GONE` instead of hanging.
- Fix: a lost packet at the end of a GSO send batch no longer stalls the connection until the
  idle timeout (local picoquic patch).
- Fix: every PATH_CHALLENGE is answered, not only the last of a burst (local picoquic patch).
- Fix: picoquic's process-wide public random state no longer indexes out of bounds when
  several picoquic threads draw from it at once (local picoquic patch).
- `reset_stream_at` is advertised and accepted under 0x1d as well as the draft-07 codepoint
  (local picoquic patch).
- WebTransport servers select the WT-Protocol by the client's offer order.
- WebTransport connections write TLS secrets to `secrets_log_file` / `SSLKEYLOGFILE`.
- `qns/`: QUIC and WebTransport Interop Runner endpoints; the `Interop` workflow runs them
  against peer stacks and the public-endpoint handshakes.

## v0.5.0rc3

- Fix: stream frames behind a peer's CONNECTION_CLOSE in one packet no longer read a freed raw
  QUIC stream context; every event carrying a stream context holds a reference to it.
- Fix: stream contexts named by events still queued at `stop()` are released with the transport.
- Fix: stream frames behind a peer's CONNECTION_CLOSE are ignored; a new stream there leaked
  its context and a stream released there was released twice (counter `stream_cb_after_close`).

## v0.5.0rc2

- `peer_address()` and `local_address()` on `QuicConnection` and `WebTransportSession` return
  `(host, port)`, available when a server connection or session is first delivered.
- Fix: a stream reset or stop issued as the peer closes the connection no longer touches a
  freed stream context (counter `tx_reattach_after_close`).

## v0.5.0rc1

- WebTransport servers select the WT-Protocol by `wt_supported_protocols` order, not the
  client's offer order.
- A WebTransport CONNECT whose WT-Available-Protocols matches nothing in
  `wt_supported_protocols` is refused with HTTP 400; a client offering none still connects.
- Fix: WT-Available-Protocols items carrying Structured Field parameters match; picowt's
  parser kept the parameters in the item.
- A refused WebTransport CONNECT reports the server's HTTP status in its error.
- A WebTransport path callback can choose the CONNECT error status, via a local picoquic patch.
- Fix: an OPEN_FLOW_CONTROL dropped on a dead connection releases its stream-context
  reference (counter `sc_destroy_fc_credit_dead_cnx`).
- Fix: a WebTransport session no longer touches its CONNECT stream after h3zero frees it
  (both FINs done); close, FIN, drain and deregister skip it (counter `wt_control_released`).
- STOP_SENDING events carry the peer's error code (raw QUIC and WebTransport), via a local
  picoquic patch.
- Fix: `QuicConnection.stop()` frees stream contexts left by an `aclose()` that timed out.
- Fix: `QuicEngine.close()` releases the datagram rings of connections whose close it never
  routed.
- Fix: the WebTransport dispatcher registry replaces a dispatcher filed for another
  transport instead of reusing it.
- An unknown `congestion_control_algorithm` raises `ValueError` from `QuicConfiguration`,
  `TransportContext.start()` and the WebTransport entry points; it used to run with no
  congestion control.
- pytest deselects `interop` and `native` by default.
- Fix: releasing a WebTransport session that never closed no longer queues a SESSION_CLOSED
  for it, which dropped its live connection's snapshot.
- Fix: lost wakes between the asyncio and network threads: the RX notify, TX wake and
  per-stream RX event flags clear by exchange; stream, datagram and TX event ring drain arms
  re-check after arming, so a writer no longer parks after the worker already drained.
- `arm_tx_event_ring_drain_pending()` returns whether the caller may wait.
- Fix: a stream we reset or stop reading releases its stream context (raw QUIC) or its h3zero
  stream, link and stream context (WebTransport) once retired, not at connection or session end;
  a WebTransport reset relies on a local picoquic patch retiring the stream when the
  RESET_STREAM_AT is acked.
- WebTransport stream data, FIN and reset events arriving after the session closed are dropped.
- Fix: a raw QUIC bidi stream we open takes application flow control on its first byte received;
  picoquic's own window could run past the RX ring and overflow it.
- Fix: no MAX_STREAM_DATA once a stream's FIN arrived; the first-touch grant goes out only when
  the handshake window is smaller than the RX ring (WebTransport sent one per stream).
- Fix: WebTransport stream reset and STOP_SENDING codes travel in the WT_APPLICATION_ERROR range
  and are mapped back on receipt (draft-ietf-webtrans-http3 §4.4); they went out raw.

## v0.5.0a4

- Fix: a WebTransport session struct is freed only once picoquic cannot reach it; the GC
  clearing a session's state freed it under a live server connection, which `stop()` then
  touched (segfault/abort at server close). A session released after `stop()` is now freed
  instead of leaked.

## v0.5.0a3

- Fix: a datagram ring is released on the worker behind every MARK queued for
  it; freed ahead of one, it was registered again and freed twice at `stop()`.
  Counters `dgram_ring_release_processed`, `dgram_table_live`, `dgram_rings_alive_total`.
- `WebTransportSession.detach()`: a session the caller built releases its transport's
  event dispatcher, which held the transport and its wake fd for good;
  `connect_webtransport` exits through it. A shared transport's other sessions keep
  their dispatcher and acceptor tasks.
- `QuicConnection.tx_sent_bytes(stream_id)` and `WebTransportSession.tx_sent_bytes(stream_id)`:
  bytes picoquic has taken from the stream's TX ring into packets.

## v0.5.0a2

- picoquic pin advanced to 1.1.53.0 (`c9088724`, 2026-10-08), picotls to `f06553b`:
  upstream's September security fixes (integer overflows in frame and length
  parsing, SACK eviction, datagram length wrap, QPACK length check), the receive-
  and send-path work, the newreno cwnd-blocked and Prague CE fixes, and the
  network-thread wake-up fix that retires our wake-on-delete patch. The CONNECT
  token patch is regenerated unchanged.
- TLS key exchange: clients offer a classic key share first (X25519, then
  SECP256R1) with the ML-KEM hybrids still advertised. picoquic now leads with
  X25519MLKEM768 and picotls sends one share, which no server without the hybrid
  and without HelloRetryRequest, aioquic and qh3 among them, can complete.
  `QuicConfiguration.key_exchange_groups` / `start(key_exchange_groups=...)`
  set the order; the hybrid first gives a post-quantum share.
- Native smoke: the picoquic self-tests run with `AIOPQUIC_WT_STRICT_CONNECT=1`,
  so they check upstream's CONNECT gate rather than our lenient one; the four
  QMUX tests are excluded, their TLS records fail with fusion AES-GCM.
- Fix: a full RX event ring no longer drops lifecycle or wake events (STREAM_DESTROY,
  FIN, RESET, STOP_SENDING, CLOSE, SESSION_CLOSED, link release, drained wakes). They
  spill to an order-preserving overflow and arrive late instead of never; a lost CLOSE
  could leave the engine routing a new connection into a dead protocol, and a lost
  drained wake parked a writer for good. `rx_overflow_pushed` and
  `rx_overflow_max_depth` count it; `rx_event_drops` now means out of memory.
- Fix: a WebTransport close reaches the wire (draft-ietf-webtrans-http3 §6). The closing
  end sends the capsule and FINs CONNECT; a client then waits for the peer's FIN and
  closes the connection with H3_NO_ERROR after a short grace, or at a one-second
  deadline. `WebTransportSession.aclose()` awaits that; `connect_webtransport` exits
  through it. Before, a WebTransport connection lingered to the idle timeout.
- `WebTransportError` is a `ConnectionError`: a refused or closed session is caught like
  a failed raw QUIC connect, with the specific type still available.
- Fix: a WebTransport client learns that the peer closed the connection; h3zero's
  client branch only set a flag, and an aiomoqt client hung after a relay closed.
- Fix: a WebTransport server sees its client's close capsule and FIN, closes the
  session and answers with its own FIN; h3zero routed those frames through the path
  entry, which ignored them, so sessions lingered to the idle timeout.
- Fix: the peer's close code and reason survive a capsule that arrives with its FIN;
  the session saw (0, None).
- Fix: a peer-initiated close is answered with our FIN on CONNECT (§6 MUST), and
  readers of a terminated session's streams return with WT_SESSION_GONE instead of
  waiting forever.
- Fix: a closed server session leaves the dispatcher's table while the server runs;
  it was held until the server stopped.
- Fix: `WebTransportSession.close()` on a full TX ring no longer raises before the
  session is marked closed; close, cleanup and FIN are rescheduled on the ring's
  drain instead. `WebTransportServer.aclose()` closes live sessions first.
- Fix: raw-QUIC `connect()` exits through `QuicConnectionProtocol.aclose()`, which
  awaits the close, so `stop()` can no longer discard it; one exit in five to twenty
  lost the close before.

## v0.5.0a1

- Fix: clients verify the server's certificate chain and name (RFC 9114 §3.1);
  every release so far accepted any certificate. `connect_webtransport(verify_peer=False)`
  or `QuicConfiguration(verify_mode=ssl.CERT_NONE)` opts out; `ca_file` /
  `QuicConfiguration.cafile` (or `load_verify_locations`) sets the trusted roots,
  certifi's bundle by default. A root file with no loadable certificate raises.
- Fix: an exception from one event's handler no longer drops the rest of the
  drained batch (WebTransport, dual-stack and raw-QUIC server dispatch, and the
  raw-QUIC client loop); it is logged and the batch continues.
- Fix: `aiopquic.versions` ignores a caller's `GIT_DIR` / `GIT_WORK_TREE`.
- Fix: writing to a WebTransport session the peer tore down raises
  `ConnectionError` instead of `RuntimeError("WT session not yet open")`.
- Fix: a single write larger than the stream's TX ring raises `ValueError`
  on raw QUIC and WebTransport; it parked the writer forever.
- Fix: the subgroup object parsers refuse a KVP value declared longer than
  its extension block before pulling it (`OverflowError`); waiting for bytes
  the block could never hold parked the stream.
- Compatibility (to be removed): the WebTransport CONNECT's `:protocol` is always `webtransport`.
  picowt followed draft-ietf-webtrans-http3-16 and sent `webtransport-h3` to
  servers advertising SETTINGS_WT_ENABLED; browsers still send `webtransport`,
  and proxygen advertises that setting yet refuses the new token with 400, so
  no release could open a WebTransport session on moqx-main :4433.
- Fix: a reset of a WebTransport stream we opened reaches peers that did not
  negotiate reset_stream_at (mvfst/moqx, quinn, aioquic). picowt's
  RESET_STREAM_AT was refused there and nothing was sent; it now falls back to
  RESET_STREAM. A reset stream's unsent bytes no longer count against the
  session's TX budget, and later or parked writes on it raise
  `WebTransportError`.
- Fix: STOP_SENDING is no longer sent on a stream we only send on, such as our
  own uni stream; peers close the connection on it (RFC 9000 §19.5). Such a
  request is dropped and counted in `tx_wrong_direction_dropped`, as is a
  RESET_STREAM request on a stream we only receive on, which picoquic already
  refused.
- Fix: stopping a transport on macOS took up to 10 s. picoquic closed its
  wake-up pipe to end the network loop, which does not interrupt `select()`;
  a picoquic patch now wakes the thread before joining it.
- Fix: a WebTransport session's TX budget (`tx_max_queued_bytes`) applies to
  that session. It was checked against the process-wide queued total, so a peer
  that vanished with bytes queued stalled stream creation on every session in
  the process until its connection timed out.
- Fix: closing a WebTransport session while data was arriving could crash.
  The session-cleanup walk freed each stream's context while data events still
  queued for it held a pointer to it; the free now waits for those events, and
  bytes left unsent are credited to the queued-bytes total at close.
- Fix: a FIN no longer overtakes the last bytes of a stream. The worker read the
  ring's tail before `fin_pending`, so a data+FIN write landing between the two
  loads sent FIN at the old tail and dropped the rest (raw and WebTransport).
- Priority outcome counters: `set_priority_applied`, `set_priority_rejected`,
  `set_priority_last_err`. picoquic's return was discarded, so an applied
  priority and one dropped by the stale-cnx guard were indistinguishable.
- `tx_event_dropped_dead_cnx` counts TX events whose cnx was freed between
  push and pop, for every event type behind that guard.
- Fix: `spsc_ring_destroy` frees only buffers an entry owns; it freed the borrowed
  stream contexts that queued WebTransport events carry.
- Fix: the WebTransport ring-full paths arm the drain before returning 1, so a
  caller awaiting `tx_event_ring_drain_event` wakes.
- Fix: `tx_event_ring_pushes` was counted on the raw push sites only, so the
  documented push/pop invariant read pops > pushes on WebTransport.
- Fix: a server (engine-routed) STREAM_DESTROY wakes a writer parked on that
  stream, as the client path already did, and a woken writer returns instead of
  allocating a fresh context for the retired stream.
- Version reporter: a from-source install reports `git describe --dirty` plus
  the branch, flags a metadata version that names another commit, and flags a
  built extension older than its hand-written sources. Wheels unchanged.
- Fix: `sim_link_bench` links `libpicotls-fusion.a`, without which it fails to
  link.
- `AIOPQUIC_WT_DEBUG` is read once instead of per WebTransport data packet.
- Tests: the stream-priority binding is exercised on a live connection; it
  shipped in 0.4.1 with none.
- WebTransport: `set_stream_priority()` on a session. The Cython binding and both
  C handlers existed with no Python caller, so priority was unreachable over
  WebTransport and the handler had never run.
- `QuicConnection.set_stream_priority()` returns the post result instead of
  `None`, so a full TX event ring is no longer a silent loss, and raises
  `ConnectionError` on a cnx that is not open.
- Fix: a closing WebTransport server retires its dispatcher registry entry.
  Entries accumulated for the life of the process, keeping dead
  loop/transport pairs addressable.
- Fix: WebTransport datagram TX backpressure. The drained event carries the session
  pointer, and `WebTransportSession.get_datagram_tx_drain_event()` exists.
- WebTransport session teardown now follows draft-ietf-webtrans-http3 §6. A
  session is terminated once a WT_CLOSE_SESSION capsule is sent *or* received,
  so a close we initiate records the state and runs the same reclaim an inbound
  one does. It resets each stream we send on (RESET_STREAM_AT on streams we
  opened, where negotiated, §4.4) and stops each stream we receive on, with
  WT_SESSION_GONE, including streams that arrive after the close. Previously a self-initiated close left
  `wait_closed()` unable to complete (2 s per context exit), left §6's "MUST
  NOT send new datagrams or open new streams" guards inert, and skipped the
  reclaim entirely — which left Cython chunks holding raw pointers to stream
  contexts the transport teardown had already freed.
- Fix: a WebTransport session no longer dereferences a cleared transport in
  `__dealloc__`. Cython does not None-check a typed cdef reference, so once
  `tp_clear` dropped it — on a GC cycle break or at interpreter shutdown — the
  deregister push was an unchecked NULL dereference. It segfaulted the aiomoqt
  suite on every run.
- Fix: `TransportContext.stop()` drains queued TX events (bounded, default
  50 ms) before deleting the network thread, which discarded them — a close
  pushed just before `stop()` never reached picoquic.

## v0.4.1

Pairs with aiomoqt 0.11.1.

- WebTransport datagram TX. WT-typed TX events are routed before the
  raw-connection guard, which also revives the stalled-link reaper.
- Per-stream priority (RFC 9000 §2.3): `set_stream_priority()`,
  `set_default_stream_priority()` and the WebTransport twin. Settable on
  an open stream. **Experimental** — opt-in and unexercised; without a
  call every stream keeps picoquic's default priority as before.
- Fix: the per-KVP read is clamped to the extensions block, so an
  over-declared value length no longer reads on into the payload.
- Fix: a KVP delta type past the 64-bit Type space is refused.

## v0.4.0

Pairs with aiomoqt 0.11.0.

- Single-port dispatch: raw QUIC and WebTransport on one UDP port.
- Pull-model datagram TX; transport-parameter, connection-ID and qlog
  accessors.
- Fix: connection accessors no longer read picoquic memory from the
  asyncio thread (crash after close).
- Crash fixes: ALPN NULL-deref, WebTransport reset-stream use-after-free,
  h3zero NULL `FILE*`.
- Delta-coded KVP extension types (d16+).
- picoquic 1.1.51.1.

## v0.4.0rc1

Pre-release for MoQ community interop testing, paired with aiomoqt
0.11.0rc1. Its notes are folded into v0.4.0.

## v0.3.11

Pairs with aiomoqt 0.10.6.

### Fixes

- **WebTransport TX use-after-free on session teardown.** When picoquic
  retires the connection + h3zero context, both become invalid, but the
  session struct outlives them. A late TX event drained afterward (e.g.
  `TX_WT_RESET_STREAM`) passed its `!s->cnx` guard on a dangling pointer and
  `h3zero_find_stream` walked a freed splay tree. The WT path now nulls the
  cached picoquic-owned pointers (`s->cnx`, `s->h3_ctx`, `s->control_stream`)
  when the connection is retired, and guards the reset path on a live
  `s->h3_ctx`.
- **picotls Fusion linked into picoquic.** Resolves `ptls_fusion_*`
  undefined-reference link failures when building with Fusion AES-GCM
  (host-tuned x86_64) by handing picoquic's `FindPTLS` the explicit
  `libpicotls-fusion.a` path.
- **Server NULL-deref when the negotiated ALPN is queried after picoquic
  trims the TLS context.** picoquic frees (`trim`s) the `ptls` context after
  the handshake, but its public `picoquic_tls_get_negotiated_alpn` still
  dereferenced it. A peer whose handshake timing lands aiopquic's ALPN query
  after the trim (surfaced by a qh3 client in the interop suite) segfaulted
  the server. Carried as a local picoquic patch
  (`patches/picoquic-alpn-null-guard.patch`, applied to the vendored picoquic
  at build time) that guards the trimmed context and falls back to
  `cnx->alpn` — which picoquic keeps across the trim — so the query returns
  the real negotiated protocol instead of crashing. To be filed upstream.
- **WebTransport reset-stream TX use-after-free (SIGSEGV).** The WT
  reset-stream TX handler dereferenced a cached `s->h3_ctx` that can already
  be freed by the time the event is drained — a crash in `h3zero_find_stream`
  → `picosplay_find` walking a freed splay tree, triggered by an incoming
  SUBSCRIBE over WebTransport. It now re-fetches the live h3 context from the
  connection (`picoquic_get_callback_context`) each cycle and bails if the
  connection is gone, rather than trusting the cached pointer. Distinct
  trigger from the session-teardown WT use-after-free above.

### Build tooling

- **`build.sh` — single front-door build.** Reconciles the vendored
  submodules to the checked-out commit, builds picotls / picoquic only when a
  fingerprint of {submodule SHAs, patches, flavor, arch, compiler, OpenSSL}
  is stale, relinks the editable extension, and verifies the *imported*
  binding resolves to this source tree (with Fusion linked on host-tuned
  x86_64). Modes: default (reconcile → build-if-stale → relink → verify,
  idempotent), `--check` (read-only doctor — reports submodule drift, a stale
  native build, or a portable wheel shadowing the editable install, and exits
  nonzero; a pre-benchmark / CI gate), `--force`, `--native`, `--install`,
  `--verify`. `build_picoquic.sh` is **removed**; its callers (CI,
  cibuildwheel, `update_submodules.sh`, sim_link) now invoke
  `build.sh --native` directly.
- **Custom OpenSSL with baked RPATH.** `OPENSSL_ROOT_DIR=/path ./build.sh`
  builds against a specific OpenSSL and bakes its RPATH into the extension, so
  it loads at runtime with **no `LD_LIBRARY_PATH`** (system builds unchanged —
  the RPATH is empty when `OPENSSL_ROOT_DIR` is unset). `OPENSSL_ROOT_DIR` is
  part of the build fingerprint, so switching OpenSSL forces a rebuild.
- **`aiopquic.versions` / `build.sh --check` report the linked OpenSSL.** They
  now print the actually-loaded `libcrypto` version + path — which dominates
  AES-GCM throughput and can differ from Python's `ssl` module. The
  at-a-glance "am I on the fast crypto?" signal.
- **Vendored submodules marked `ignore = dirty`** in `.gitmodules`, so
  patch / build churn under `third_party/*` no longer appears in
  `git status`.

### Testing

- **Cross-stack QUIC interop, both directions, now validated.** The
  `tests/interop/{test_qh3,test_aioquic}.py` suites now exercise
  byte-faithful transfers (CRC-checked, up to 100 MB) with the pure-Python
  **qh3** and **aioquic** stacks as *both* client and server. The
  foreign-client → aiopquic-server cases were previously skipped on a
  mis-diagnosis (blamed on a "Python 3.14 stack interaction"); the real
  cause was the test harness draining a WebTransport-only `_event_queue` on
  a raw-QUIC server — corrected to the raw-QUIC `quic_event_received` path.
  aiopquic's raw-QUIC server RX is byte-faithful against both foreign
  stacks. qh3-as-client also needs a small peer-side workaround for a qh3
  bug (it builds `asyncio.StreamWriter` with `protocol=None`, which crashes
  `drain()` on every Python). Peers are pip-installable
  (`pip install qh3 aioquic`) — no native build required.

## v0.3.10 (2026-06-29)

Pairs with aiomoqt 0.10.5. No public API changes — tooling, CI, and docs.

### Tooling

- **`update_submodules.sh` — gated submodule pin advancer / surveyor.** Surveys and (with `--advance`) advances the vendored `picoquic` / `picotls` / `liburing` pins to the newest upstream commit that still builds and passes the test suite. The default run is a zero-side-effect dry-run drift report (pin SHA vs upstream, commits behind, version delta). `--advance` checks out the candidate, rebuilds (`build_picoquic.sh`), runs `pytest -m "not interop"` as the gate, and stages the pin on pass; on failure it restores the original pin and stops (fail-fast), with `--walk` to step back to the latest passing commit. `picotls` is treated as a *derived* pin that follows picoquic's blessed PTLS tag rather than its own master; `liburing` is held (it is `find_library()`'d, blessing no version). Flags: `--only`, `--to`, `--walk`, `--force`, `--no-build`, `--commit`.
- **`bench_vint_codec.py`** prints a SUMMARY block (vi64-vs-RFC9000 codec ratio + `push_vint`/`pull_vint` dispatch overhead with a one-line verdict); docstring run command corrected.

### CI

- **s2n-quic interop peer build hardened.** The native `s2n-quic-qns` interop peer is pinned to release tag `v1.83.0` for reproducibility and built with the `@beta` Rust toolchain instead of `@stable`: s2n-quic ships no `Cargo.lock`, so cargo floats `s2n-tls` to its newest 0.3.x, whose MSRV can outrun the runner's current stable (e.g. s2n-tls 0.3.39 needs rustc 1.89 while stable was 1.88). `beta` is always stable+1 and folds back once stable catches up. The clone now runs *before* the `rust-cache` step, which executes `cargo metadata` in the workspace to compute its key and otherwise errored ("cwd does not exist") on a cache miss.

### Docs

- `pyproject.toml` wheel-matrix comment corrected: builds target cp312 / cp313 / cp314 (Python 3.12+), not "cp314 only / 3.14+".
- `DATAFLOW.md` config table: `idle_timeout` default is 30 s (matches picoquic), not 10 s; removed a stale 10s-rationale comment block left in `QuicConfiguration` directly above the correct 30 s block.

### Vendored pins shipped

- picoquic `d6c5653d` (1.1.49.2) · picotls `bfa6787` · liburing `5227d48b` (2.7) — reported at runtime by `python -m aiopquic.versions`.

## v0.3.9 (2026-06-20)

### Multi-version negotiation (raw-QUIC ALPN list + WebTransport WT-Protocol)

- **Raw-QUIC multi-ALPN.** A `QuicConfiguration` with more than one `alpn_protocols` entry now negotiates instead of offering only the first. The client advertises the full ordered list in its TLS ClientHello (via picoquic's `request_alpn_list` callback + `picoquic_add_proposed_alpn`, from a bridge-owned string array); a server selects the highest mutually-supported ALPN via `picoquic_set_alpn_select_fn_v2` (server preference, RFC 7301). A single-element list keeps the previous `default_alpn` fast path unchanged. No upstream picoquic patch needed — this uses picoquic's existing public callback (the one its own demo client uses).
- **Clean no-common-ALPN failure.** When client and server share no ALPN, the handshake now fails `connect()` promptly with a `ConnectionError` instead of hanging until the idle timeout: `QuicConnectionProtocol.wait_connected()` is rejected on a pre-handshake `ConnectionTerminated` (WRONG_ALPN) rather than only setting the closed event.
- **WebTransport WT-Protocol.** The server selects a subprotocol from a configured allowlist (`serve_webtransport(wt_supported_protocols=[...])` → `picowt_select_wt_protocol`; h3zero emits the `WT-Protocol` response header automatically); the client captures the selected value at CONNECT acceptance. Both sides read it back via `WebTransportSession.negotiated_protocol`. WT-Protocol is optional, so no overlap still establishes the session with `negotiated_protocol == None` (version policy belongs to the application).
- `TransportContext.start(alpn_list=[...])` is the low-level knob underneath both the client offer and the server allowlist.

### draft-18 groundwork — vi64 varint codec

- `Buffer.push_uint_vi64` / `pull_uint_vi64` (`_buffer.pyx`) and `StreamChain.pull_uint_vi64` (`_streamchain.pyx`): the draft-18 §1.4.1 variable-length integer (leading-1-bits length prefix, 1–9 bytes, full uint64; non-minimal encodings accepted on decode, minimal on encode). Distinct from the RFC 9000 2-bit-prefix varint, which is untouched — these are additive, inert until d18 wiring consumes them (zero behavioral risk for d14/d16). Validated against draft-18 Table 2.
- `StreamChain.parse_object_subgroup_vi64` and `encode_object_subgroup_vi64` (`_streamchain.pyx`): draft-18 twins of the subgroup-stream object-body codec — identical body shape, vi64 instead of the RFC 9000 varint — so the d18 data hot path stays in C while the d14/d16 functions are left byte-for-byte unchanged.

## v0.3.8 (2026-06-14)

### Report the real negotiated ALPN

- `ProtocolNegotiated` / `HandshakeCompleted` now carry the ALPN that TLS actually negotiated (read from picoquic via `picoquic_tls_get_negotiated_alpn`), not `alpn_protocols[0]`. Reporting the first *configured* protocol was correct only while exactly one ALPN was offered; a client offering multiple versions (e.g. `["moqt-16", "moq-00"]`) would otherwise believe it was speaking its first preference regardless of what the peer selected, and derive the wrong protocol version. Enables correct multi-version negotiation in higher layers (aiomoqt 0.9.8). New `TransportContext.get_negotiated_alpn(cnx_ptr)` exposes it; falls back to the configured first ALPN only when exactly one was configured (else `None` — a multi-version offer can't be guessed).

## v0.3.7 (2026-06-14)

Pairs with aiomoqt 0.9.7.

### Saturation / stream-churn under load

- Aggregate TX gate: `tx_max_queued_bytes` (default 4 MiB) bounds total un-transmitted bytes across all streams, alongside the per-stream `stream_ring_cap` (4 MiB). With aiomoqt's per-stream `tx_max_inflight_bytes` (1 MiB) this is the two-budget producer model — bounded RSS and latency under high group/stream churn.
- Cooperative yield at the raw-QUIC stream-creation boundary + bounded `next_event` ingest (deque) keep the asyncio loop responsive when producers run ahead.

### Teardown livelock fix

- Sends on a closed connection now suspend (`sleep(0)`) before their no-op return, and a public `closed` property is exposed. Without the suspend a producer spinning on a dead connection could never receive cancellation (100% CPU at exit).

### Liveness / config

- QUIC keep-alive, opt-in via `keep_alive_interval` (raw QUIC **and** WebTransport); `idle_timeout` reverted 10s → 30s.
- New `QuicConfiguration` parameters: `socket_buffer_size`, `qlog_dir`.
- `congestion_control_algorithm` default `"bbr1"` — loss-tolerant and free of the picoquic bbr-v3 sub-128µs-RTT cwnd freeze (upstream #2118).

### Clarity / diagnostics

- Data-ring vs event-ring API rename pass: per-stream byte rings (`sc->tx` / `sc->rx`) now say `data_ring` explicitly, SPSC rings say `event_ring`; adds `rx_data_ring_cap` and ring-cap macro disambiguation.
- Abnormal connection-close + stream-reset logging (interop / drop diagnosis).
- WT `_on_event` dispatch reordered hot-branches-first; picotls bumped to bfa6787.

## v0.3.6 (2026-06-07)

### WT pull-model migration (parity with raw-QUIC)

- WT data streams now use per-stream `sc->tx` byte ring + `picoquic_mark_active_stream_v2` (preserves `app_stream_ctx`), matching the raw-QUIC pull-model lifecycle. Eliminates per-callback `h3zero_find_stream` splay-tree lookup on every send.
- `WebTransportSession.send_stream_data_drained` symmetric to `QuicConnection.send_stream_data_drained`: edge-trigger backpressure via per-stream `tx_drain_pending`.
- `STREAM_DESTROY` event surfaced to user code so per-stream dicts (`_data_streams`, `_stream_tx_ctxs`) self-clean without explicit teardown.
- `picohttp_callback_free` forwards stream-released → universal sc destroy on raw-QUIC + WT. WT-side sc destroy gap from 0.3.5 closed for normal lifecycle (saturation orphan deferred — see Known Issues).

### Perf delta vs 0.3.5

- 5-run WT loopback at saturation (`-P 1 -s 4096 -g 10000 -r 0 -t 30 -i 30`): **2540 Mbps / p99 35.8 ms** vs 0.3.5 baseline 2233 Mbps / p99 49.7 ms. **+14% throughput / −28% p99.** Run-to-run variance also tighter post-session. Root cause: patch 0004 below.

### picoquic submodule advance + drop all local patches

- Pin advanced through `6a147578` → `eee50c1d` → `d6c5653d` (PR #2107 merged upstream). All four local patches landed in upstream picoquic — **`third_party/picoquic` is now vanilla upstream**.
- Patch 0003 (h3zero forwards `picoquic_callback_stream_released` as `picohttp_callback_free` so apps can release per-stream context mid-session) — upstream.
- Patch 0004 (`picoquic_mark_active_stream` with NULL `app_stream_ctx` preserves the existing value via `picoquic_mark_active_stream_v2`) — upstream; eliminates per-callback h3zero lookup; primary driver of the +14% / −28% delta.

### Lens B primitives + observability

- Per-stream typed pressure primitives: `stream_tx_buf_used(sid)`, `arm_stream_tx_drain_pending(sid)`, `clear_stream_tx_drain_pending(sid)`. Lets higher layers express "wait until per-stream sc->tx drains below N bytes" without leaking sc internals.
- `path_quality()` bridge exposing `picoquic_get_default_path_quality` (`cwin`, `bytes_in_transit`, `smoothed_rtt`, `pacing_rate`, `bytes_lost`, `bytes_sent`, `bytes_received`).
- `SIGUSR2` dump extension: per-cnx `path_quality` block with **BBR FREEZE SUSPECT** marker when `cwin ≈ 5 MSS` AND `pacing_rate` drops sharply (highlights picoquic#2118 reproduction).
- `send_stream_data_drained` robustness: catch up to picoquic's `wt_callback_free` change in `worker_callback_close` (rather than NULL-deref); propagate cancellations through `tx_drain_pending` so callers don't hang.

### Per-site sc lifecycle counters

- 12 counters across all sc create / ref / destroy call sites, exposed in `TransportContext.counters`:
  - Per-ctx: `sc_create_raw_quic`, `sc_create_wt_link`, `sc_ref_fc_credit`, `sc_destroy_wt_link_callback_free`, `sc_destroy_wt_link_close_walker`, `sc_destroy_fc_credit_pushfail`, `sc_destroy_fc_credit_worker`, `wt_callback_free_skipped`.
  - Process-wide: `sc_ref_chunk_wrap_total`, `sc_destroy_chunk_dealloc_total`, `sc_destroy_rx_event_total`, `sc_create_python_helper_total`, `sc_destroy_python_helper_total`.
- Invariant: `Σ creates + Σ refs == Σ destroys` at process end. Per-site imbalance localizes leaks. The split `cnt_sc_destroy_wt_link_{callback_free, close_walker}` is set at call sites (not inside `aiopquic_wt_stream_link_destroy`) so they remain safe under cnx-teardown when `link->session` may already be freed.

### Nomenclature pass (partial)

- `tx_ring` / `rx_ring` → `tx_event_ring` / `rx_event_ring` everywhere. SPSC event-rings now consistently distinguished from per-stream data byte-rings (`sc->tx`, `sc->rx`).
- `tx_pressure` / `tx_count` / `tx_capacity` and `get_tx_drain_event` renames to follow (deferred to 0.3.7 / 0.4.0).

### Build

- `AIOPQUIC_PERF=1` is now the **default** in `build_picoquic.sh` (host-tuned `-O3 -march=native -flto -fno-plt`). Bare `./build_picoquic.sh` now produces fast builds.
- `AIOPQUIC_WHEEL_BUILD=1` is the escape hatch: suppresses host tuning for portable wheel / CI builds.

### Cosmetic

- Suppress h3zero "Received a connection close request" stdout banner on WT clients (`h3_ctx->no_print = 1`). Raw-QUIC has no equivalent print; this matches WT logging to raw-QUIC.

### Known issues (deferred)

- **Pub-stream orphan at saturation.** Under sustained max-rate sends (typically `-P 1 -g 200 -r 0`), ~30% of publisher-side WT streams have their `picoquic_callback_stream_released` callback deferred until session close. All orphans clear at session close, so the leak is bounded, not permanent. Sub-saturation workloads (`-r ≤ 80K obj/s`, even at `-g 100 -P 8`) are completely clean. Per-leaked-link memory cost is bounded by `AIOPQUIC_TX_STREAM_RING_CAP_DEFAULT = 4 MiB`. Localized to picoquic-side `delete_stream_if_closed` timing under high churn; root cause investigation continues in 0.3.7.
- **Shutdown rx_event_ring drain miss.** At cnx-teardown picoquic's `picosplay_empty_tree` cascade fires `callback_free` for every remaining stream, pushing `STREAM_DESTROY + LINK_RELEASE` pairs into `rx_event_ring` after the dispatcher reader has detached. These events sit unprocessed until process exit. Bounded by `(stream count at close) × event size`. Correct fix is worker-side flush before join; deferred.
- **Double-free at `-P 8 -g 200`.** ASan-confirmed (2026-05-31), runtime crash signature. Same family as the orphan + drain-miss above. Deferred.
- **picoquic #2118 BBR ProbeBW_UP cwnd freeze on sub-128 µs RTT loopback.** Operator-overridable workaround: `--cc-algo newreno` or `bbr1`, or use Christian's purpose-built `c4` algorithm (1 ms RTT floor specifically for low-delay paths). Adaptive `MINRTT_THRESHOLD` PR pending upstream; Christian green-lit the design ("the relative comparison proposal makes sense").

## v0.3.5 (2026-05-25)

### RX flow control (release-blocker fix)

- Hysteresis-gated, per-cycle FC push: `drain_rx` / `drain_rx_callback` dedupe `SPSC_EVT_TX_OPEN_FLOW_CONTROL` to at most one per stream per cycle; further skipped when `rx_consumed` hasn't advanced by `ring_cap / 16` (~256 KB at default 4 MB cap). Reduces FC events from ~280K/s to single thousands/s, eliminating the `rx_event_ring` overflow cliff.
- `aiopquic_stream_ctx_t.bytes_pending_release` atomic + reference-counted `StreamChunk`. Worker grant = `buf_free − pending`. `AIOPQUIC_FC_RAW=1` bypasses for diagnostics.
- Sender-side sc lifecycle gap: no terminal callback after our TX FIN; bounded by stream count, deferred to 0.3.6 (xfail test surfaces it).
- WT-side sc destroy: `picohttp_callback_free → wt_link_destroy` not firing under MoQT subgroup workloads (`sc_destroyed_total = 0`). Bounded by stream count × ring_cap; deferred to 0.3.6.

### Observability

- Process-wide counters: `sc_{created,destroyed,alive}_total`, `chunks_alive_total`, `sc_rx_bytes_{pushed,popped}_total`, `sc_rx_bytes_in_flight`. Per-cnx: `fc_credit_{pushed,handled,dropped}`. All in `TransportContext.counters`.
- `dump_all_counters` per-stream walk is opt-in via `AIOPQUIC_DUMP_PER_STREAM=1` (default ctx-level dump is safe; per-stream walks deref stale `_stream_ctxs` entries — proper cleanup deferred).
- `TransportContext.enable_sigusr2_dump()` low-level entry; aiomoqt's `taskdump.install()` remains canonical.

### CC engagement (root-cause fix)

- `picoquic_register_all_congestion_control_algorithms()` now called at `TransportContext.start()`. Without it `cnx->congestion_alg` was NULL → cwin pinned at IW=15360. Raw-QUIC: ~575 Mbps → 2+ Gbps.

### TX pull-model

- `TransportContext.tx_send_stream(cnx, sid, data, end_stream, ring_cap)` — low-level pull primitive with per-`(cnx, sid)` sc lifecycle. Raises `BufferError` on ring-full.
- Legacy push events `SPSC_EVT_TX_STREAM_DATA` / `_FIN` (codepoints 128/129) removed; reserved one release cycle.
- Engine-path `_enqueue_raw` dispatches `_EVT_STREAM_TX_DRAINED` (fixes 2-proc pull-model producer hangs).

### TX/RX ring caps

- `aiopquic_ctx_create(tx_cap, rx_cap, low_water_pct)` — independent per-direction caps. Defaults: TX 2048, RX 16384 entries (was shared 262144). `AIOPQUIC_TX_RING_WAKE_PCT` env override.
- `TransportContext.__cinit__` accepts `tx_ring_cap` / `rx_ring_cap` / `tx_ring_low_water_pct` (back-compat: positional `ring_capacity` still works).

### Tests

- `tests/bench/test_rx_fc_counters.py` (4 tests, 1 xfail for the sender-side sc gap).
- `tests/bench/test_rx_bloat_during_load.py` — RSS-bound, parametrized over QUIC and WT.

### Docs

- `WAKE_PROTOCOL.md` rewritten: event-vs-data ring model, four-datapath summary, QUIC-vs-WT differences, naming intent (`tx_ring → tx_event_ring` rename deferred to 0.3.6). Existing 8 sequence diagrams + SIGUSR2 triage retained.

### Tooling / observability surface

- `--cc-algo` flag on `MOQTServer` / `MOQTClient` and 11 example tools; default BBR.
- `python -m aiopquic.versions` / `aiopquic-versions` enriched with picoquic + picotls `git describe --tags --always --long` + commit date + subject.
- `AIOPQUIC_RX_LOG=1` surfaces `rx_event_drops` and `rx_byte_ring_overflow` on stderr.
- `[tool.ruff] line-length = 100` (matches aiomoqt).

### Build

- `AIOPQUIC_PERF=1` env switch in `build_picoquic.sh`: host-tuned `-O3 -march=native -flto` + Fusion AES-GCM on x86_64 + `DISABLE_DEBUG_PRINTF`. Default OFF; never used in PyPI wheels.
- `AIOPQUIC_IO_URING=1` env switch (EXPERIMENTAL / DORMANT). Builds `picoquic_packet_loop_uring` into `libpicoquic-core.a` and statically links liburing; no runtime effect today (worker still uses portable loop). Linux-only. ABI footgun documented; setup.py mirrors `PICOQUIC_WITH_IO_URING` to picoquic build and Cython compile.
- New patch `patches/0002-picoquic-sockloop-drop-system-io_uring-header.patch` (dead code when `WITH_IO_URING=OFF`).
- Wheel perf flags via `[tool.cibuildwheel.linux.environment]`: `-flto` + `DISABLE_DEBUG_PRINTF` for all Linux; x86_64 adds `-march=x86-64-v3` + `PTLS_WITH_FUSION` (Haswell+; older systems install via sdist).
- Vendored `third_party/liburing` submodule pinned at `liburing-2.7`; auto-fetched / built static-only when `AIOPQUIC_IO_URING=1`, inert otherwise.
- `bootstrap_python.sh`: `PYTHON_VERSION="cpython-3.14"` (unambiguous GIL build); adds `setuptools_scm[toml]>=6.2` for editable installs.

## v0.3.4 (2026-05-19)

### TX stale-cnx UAF guard

The peer's `CLOSE_CONNECTION` (or app-side close, or timeout) can
free a `picoquic_cnx_t*` between Python's `push_tx` and the C
worker's SPSC pop. The previous `if (!cnx)` guard only caught
explicit NULL — not a stale-but-non-NULL pointer to freed memory.

Surfaced as `picoquic_create_stream` NULL-page faults on macOS at
multi-stream small-object unbounded-rate publishes. Same shape as
the `TX_CLOSE` UAF fixed in 0.3.2, but in the other TX_* handlers
(`MARK_ACTIVE`, `STREAM_DATA`, `STREAM_FIN`, `DATAGRAM`,
`STREAM_RESET`, `STOP_SENDING`, `OPEN_FLOW_CONTROL`,
`SET_APP_FLOW_CONTROL`).

Fix: factor the live-cnx-list walk that 0.3.2 added inline for
`TX_CLOSE` into a `static inline aiopquic_cnx_is_alive()` helper.
Apply the helper at the TX dispatch entry — every TX_* handler is
now UAF-safe. The `TX_CLOSE` case loses its duplicate inline walk.

Walk cost: O(N_cnx) per TX event. For aiomoqt's current publisher /
client shape (1–2 cnxs) it's a few pointer compares per event —
effectively free. Marked TODO for replacement with a generation
counter (O(1)) if a many-cnx relay role emerges.

WT events (SPSC IDs 136–142) bypass the new guard via a short-circuit
at the dispatch entry. Their `entry->cnx` is an
`aiopquic_wt_session_t*`, not a `picoquic_cnx_t*`; for `TX_WT_OPEN`
specifically the picoquic cnx doesn't exist yet (it's created inside
`picowt_prepare_client_cnx`). Walking picoquic's live-cnx list with a
wt_session pointer always misses and dropped every WT TX event,
timing out WT CONNECT at 10 s. WT sessions own their own lifecycle
in `aiopquic_wt_handle_tx`.

### `QuicConnection.send_stream_data_drained()` — async send with built-in backpressure

New high-level method that bundles ring-saturation wait + soft post-
send yield around `send_stream_data`. The "obvious correct way" to
send from an async producer loop:

```python
await quic.send_stream_data_drained(stream_id, data, end_stream=False)
```

Composes the existing primitives (`tx_pressure`, `get_tx_drain_event`,
`send_stream_data`) so any caller using this gets worker-thread-aware
pacing without copying the heuristic. Behavior layered into one
coroutine:

- **Hard ring guard**: `tx_pressure > hard_wait_at` (default 0.9)
  awaits the SPSC drain event before queuing.
- **Send**: atomic `send_stream_data` (push + MARK_ACTIVE + worker
  wake under one GIL hold; all-or-nothing on BufferError).
- **Soft yield**: after a successful send, `tx_pressure > soft_yield_at`
  (default 0.5) does `await asyncio.sleep(0)` so the worker thread
  sees the GIL. Avoids the count-based heuristic that starved the
  worker on fast Python paths (notably Linux + UDP GSO).
- **BufferError retry**: ring went full between the pressure check
  and the send — await drain, retry the same buffer.

Application-level policies (byte budgets, fairness across streams,
etc.) belong above this layer. aiomoqt 0.9.5's `MOQTSession.
stream_write_drain` shrinks accordingly: only the bytes-aware
producer-budget policy stays in MOQT land; the transport-level wait/
yield mechanics move down here.

Raw-QUIC only in this release. The WT data-stream send path still
uses the older push model (`push_stream_data` → `TX_STREAM_DATA` with
inline payload → `picoquic_add_to_stream`), so it has no per-stream
`sc->tx` byte ring and no edge-trigger drain event. `WebTransportSession`
therefore doesn't expose `get_tx_drain_event` / `tx_pressure` and the
WT path keeps the existing polling-sleep fallback.

Deferred architectural follow-up: migrate WT data streams to the
pull model (per-WT-stream `sc->tx` + `tx_send_atomic` + MARK_ACTIVE
+ `prepare_to_send`). That gives WT real per-stream backpressure —
essential because publishers commonly multiplex streams with very
different object sizes and pacing profiles, where a per-session
waker would be a half-measure. The data streams are real QUIC streams
under picowt; the divergence is implementation history, not a picowt
constraint.

## v0.3.3 (2026-05-18)

Pairs with [aiomoqt 0.9.5](https://pypi.org/project/aiomoqt/0.9.5/).

### `QuicConnection.tx_pressure(stream_id) -> float`

New public method: returns the TX-ring fill ratio in `[0.0, 1.0]`.
A soft companion to the hard `BufferError` boundary that
`send_stream_data` already raises. Tight send loops can use this to
release the GIL when the picoquic worker has pending TX entries to
drain, avoiding count-based yield heuristics that can starve the
worker on fast Python paths.

`stream_id` is reserved for future per-stream ring accounting; today
the ring is connection-global, so the returned value is global.
aiomoqt 0.9.5 uses this in `MOQTSession.stream_write_drain` to
auto-yield under pressure.

## v0.3.2 (2026-05-16)

Pairs with [aiomoqt 0.9.4](https://pypi.org/project/aiomoqt/0.9.4/).
Send-path perf wins + a macOS-only UAF that crashed at session close.

### TX_CLOSE UAF (macOS argo segfault)

`SPSC_EVT_TX_CLOSE` dereferenced a stale `cnx*`: the peer's
CLOSE_CONNECTION could free the cnx between the Python push and the
worker's pop, and any `cnx->state` read (including a state guard)
hit the freed pointer. macOS exposed it as `picoquic_close+0x1c`
segfaults at session teardown.

Fix: walk picoquic's live-cnx list to confirm the pointer is still
valid before calling `picoquic_close`. Two commits: `517928a`
restored a state-guard scaffold, `005de88` replaced it with the
live-list walk.

### Perf

- `send_length_max = 65535` (GSO max) — single sendmsg covers a
  full 64KB worth of UDP datagrams on Linux.
- Cython `drain_rx_callback` — coalesces stream-data events in C
  before they cross into Python.
- Cython `parse_object_subgroup` / `encode_object_subgroup` — moves
  the hot MoQT body-shape parser into the binding.
- Event-driven TX backpressure — `SPSC_EVT_STREAM_TX_DRAINED` wakes
  per-stream waiters when the worker drains, replacing the polling
  loop the higher level had been using.

### Platform fix

`AIOPQUIC_GSO` env override + Darwin defaults: macOS has no
UDP GSO, so `do_not_use_gso=1` and `send_length_max=0` are the
defaults there. Linux gets the GSO send_length_max=65535 default.

### Picoquic pin

Advanced to upstream `2b1e14d5` + open PR #2097 ("Do not reschedule
already closed connection") as a build-time patch.

## v0.3.1 (2026-05-12)

Receiver-side dispatch perf. The 0.3.0 release fixed durability +
backpressure; 0.3.1 attacks the per-chunk Python dispatch cost that
was the sustained-rate wall on Ryzen WSL2 (~534 Mbps consumer cap).
0.3.1 moves the coalescing into Cython: when the picoquic worker
fires multiple stream_data callbacks for the same stream in quick
succession, `drain_rx` now drops the redundant no-data SPSC events
that the C-side per-stream byte ring already absorbed. Net result:
**87% fewer Python `_on_event` dispatches per session**, 10× lower
mp-loopback latency, ~3× higher sustained ceiling on the same box.

Sustained verification at this commit (Ryzen WSL2, mp-loopback,
30 s windows, paired with aiomoqt 0.9.3):

| Target | Delivered | avg lat (0.3.0 / 0.3.1) | Loss |
|---|---|---|---|
|  250 Mbps |  250 Mbps |  32 ms / **3.9 ms**  | 0 |
|  500 Mbps |  506 Mbps | 567 ms / **8 ms**    | 0 |
|  980 Mbps |  987 Mbps | 3938 ms / **65 ms**  | 0 |
| 1500 Mbps | 1.3-1.4 Gbps | — / ~150 ms       | 0 |

Cross-platform sanity on argo (Apple M4, 4P+6E, native macOS — no
WSL vSwitch overhead):

| Target | Tx | Rx | avg lat |
|---|---|---|---|
| 250 Mbps  | 253 Mbps  | 261 Mbps  | **0.5–0.9 ms** |
| 500 Mbps  | 506 Mbps  | 526 Mbps  | **1–2 ms**     |

Sub-millisecond MoQT delivery on native macOS at quarter-Gbps was
not previously visible — WSL2's UDP loopback floor (3.2 Gbps with
~1.5 ms native syscall cost) was masking it.

### Cython drain_rx coalescing (the big one)

`drain_rx` already pops ALL bytes available in `sc->rx` on the
FIRST event it sees for a stream this cycle. Subsequent SPSC
events for the same stream therefore find `avail == 0` and emit
events with `data=None` — pure dispatch waste that Python had to
walk through. 0.3.1 drops those no-data DATA events in Cython
before they reach Python. FIN events still emit unconditionally
(they carry end-of-stream regardless of data presence).

Common path: applies to both raw-QUIC `SPSC_EVT_STREAM_DATA` and
WT `SPSC_EVT_WT_STREAM_DATA`.

cProfile diff on 30 s aiomoqt subscriber @ 250 Mbps mp-loopback:

| metric                        |    0.3.0 |   0.3.1 | delta  |
|-------------------------------|---------:|--------:|-------:|
| total function calls          |   55.7 M |  31.4 M | -44%   |
| `_on_event` (aiopquic) calls  |  1,459 K |   186 K | -87%   |
| `_on_event` (aiomoqt) calls   |  1,459 K |   186 K | -87%   |
| `put_nowait` calls            |  1,567 K |   357 K | -77%   |
| `_on_event` self-time         |   3.09 s |  0.38 s | -88%   |

`drain_rx` is now spending its time on actual payload deliveries
instead of shuttling empty events. Receiver ceiling on Ryzen WSL2
moved from ~534 Mbps to ~1.4 Gbps (the new wall is single-Python-
process receive CPU, not dispatch).

### WT `setdefault(sid, asyncio.Queue())` allocation bug

`dict.setdefault(key, default)` evaluates its default every call,
even when the key is present. The four WT event dispatch sites
that used `self._stream_inbox.setdefault(sid, asyncio.Queue())`
were therefore allocating a fresh asyncio.Queue (plus its
internal asyncio.Lock) on every inbound WT event — 1.46 M wasted
allocations per 30 s session at 250 Mbps. After fix: 30.8 K
allocations (only the genuine new-stream cases).

Replaced with explicit `get` + create-if-None at 4 sites
(`receive_stream_data`, `_EVT_WT_STREAM_DATA`, `_EVT_WT_STREAM_FIN`,
`_EVT_WT_STREAM_RESET`). Raw QUIC path doesn't use this idiom — no
equivalent fix needed.

### `WT-Available-Protocols` plumbing (WebTransport subprotocols)

The WT CONNECT request constructed by aiopquic previously hardcoded
`NULL` for picoquic's `wt_available_protocols` argument, so clients
had no way to advertise subprotocols in the WebTransport handshake.
This broke MoQT-over-WT version negotiation per moq-transport-16 §3.1
("MOQT uses ALPN in QUIC and `WT-Available-Protocols` in WebTransport
to perform version negotiation"): moxygen-based relays could not see
the offered protocol set, fell back to legacy CLIENT_SETUP version-
array parsing, and rejected the connection. Discovered 2026-05-13
when basic adaptive_bench WT → mvfst (test.moqx.akaleapi.net) was
broken in 0.9.x but fine in 0.8.2 (qh3 silently masked the missing
header in the prior transport).

The fix:

- `WebTransportClient.__init__` accepts `wt_available_protocols:
  list[str] | None`. Stored on the session; opaque list of
  subprotocol identifiers — aiopquic does no interpretation.
- `connect_webtransport(...)` forwards the same kwarg.
- `WebTransportClient.open()` SF-list-formats the list per RFC 9651
  (each value double-quoted, comma-joined) before push_open, since
  picoquic copies the value verbatim into the QPACK literal — it
  does not do Structured Fields formatting on its side.
- `aiopquic_wt_open_params_t` (the SPSC payload) gets a
  `protocols_len: uint16_t`; bytes packed after the path block.
- C-side TX_WT_OPEN handler unpacks the protocols string and passes
  it to `picowt_connect` instead of NULL. Empty list still passes
  NULL (no header on the wire).

Layer-clean: aiopquic stays MoQT-agnostic. The string the caller
hands us goes on the wire verbatim. aiomoqt (0.9.3) is the one
that decides what to advertise based on its draft.

### `aiopquic.exceptions.StreamUnderflow` (layer cleanup)

`StreamChain` previously did `from aiomoqt.messages.base import
MOQTUnderflow` inline in `pull_*` helpers — a transport-layer
module importing from an upper-layer protocol library. New
`aiopquic.exceptions.StreamUnderflow` exception (same `(pos,
needed)` shape) replaces those raises. Aiomoqt 0.9.3 aliases
`MOQTUnderflow = StreamUnderflow` so existing `except` sites in
that layer keep working unchanged. No upward imports remain in
aiopquic.

### Compatibility

- `aiopquic.exceptions.StreamUnderflow` is the canonical exception
  raised by `StreamChain.pull_*` going forward. Callers that
  imported `MOQTUnderflow` from `aiomoqt.messages.base` still
  catch the same exception (alias).
- No ABI/protocol/wire change. Wire-level behaviour identical to 0.3.0.

## v0.3.0 (2026-05-11)

Receiver-side durability + WT backpressure. The 0.2.x WT path
ack'd inbound bytes synchronously into a transient SPSC ring entry
regardless of consumer drain rate, so a slow consumer led to UDP
kernel buffer overflow → packet loss → thousands of parse rejects
at 1+ Gbps in aiomoqt mp-loopback. v0.3.0 moves WT RX onto the same
per-stream byte-ring + drain-driven `picoquic_open_flow_control`
architecture raw QUIC already used correctly. Effect: data loss is
replaced by honest latency growth (the TCP trade-off) — slow
consumers back-pressure the publisher all the way to TX pacing
instead of silently dropping packets.

Sustained verification at this commit (Ryzen WSL2, 60 s windows):

| Target rate | Delivered | avg latency | Loss |
|---|---|---|---|
|   83 Mbps |   83 Mbps |    5 ms | 0 |
|  249 Mbps |  249 Mbps |   32 ms | 0 |
|  490 Mbps |  493 Mbps |  567 ms | 0 |
|  980 Mbps |  534 Mbps (capped) | 3938 ms | 0 |

The 534 Mbps cap at 980 Mbps target is the aiomoqt consumer-CPU
saturation point — Phase B holds data integrity (0 loss in 3.6M
objects) but the queue grows. At sub-saturation rates the latency
floor is tight (5 ms avg at 83 Mbps). Aiopquic raw-QUIC sustained
holds 2.5 Gbps with 0 errors over 5 s — the bound at the aiomoqt
layer is parser/dispatch CPU, not transport.

Pre-v0.3.0 aiomoqt mp-loopback parse-reject counts (15 s runs):
250M = 1-2, 500M = 2, 1000M = 4063, 1500M = 7130, 2000M = many.

### SPSC RX-event ring durability (A0/A1/A2)

The `aiopquic_stream_cb` callback silently dropped events when the
RX SPSC event ring filled — bytes for raw-QUIC streams were already
in the per-stream `sc->rx` buffer, but the notification event was
gone, so asyncio was never told the bytes arrived. Short streams
whose only callback fell in an overflow window appeared missing
from the receiver's stream dict (the "split-write stream-loss"
investigation reproducer at `tests/bench/bench_split_writes_stress.py`).

- `event_ring_capacity` knob on `QuicConfiguration`, plumbed through
  `_start_transport`. Defaults to 262144 entries (was 4096).
- New worker counters `worker_rx_event_drops` /
  `_drops_stream_data` / `_byte_ring_overflow` exposed on
  `TransportContext` for diagnostics.

### Drain coalescing (C1/C2)

- **C1**: rx-side eventfd coalesce. `aiopquic_notify_rx` writes the
  wake fd only on the 0→1 transition of `rx_notify_pending`.
  `drain_rx` now (a) drains the ring snapshot, (b) RELEASE-stores
  pending=0, (c) drains the wake-fd counter, (d) re-arms via a
  fresh wake-fd write if the ring is still non-empty. Re-arm closes
  the race where a producer observed pending=1 between our
  peek-empty and pending=0 and skipped its own wake.
- **C2**: tx-side wake-up coalesce. `tx_send_atomic` invokes
  `picoquic_wake_up_network_thread` only on the 0→1 transition of
  `tx_wake_pending`. The packet-loop wake handler clears the flag
  back to 0 BEFORE its drain-until-empty loop, so any push that
  races against the worker either lands in the loop's next peek or
  causes a fresh wake.

Throughput impact on `bench_split_writes_stress`:
`500s × 60o × 1024B` went from 3,566 → 6,255 Mbps (+75%) vs
pre-coalesce baseline.

### C5: env-gated overflow log

Replace `fprintf(stderr,...)` on RX byte-ring overflow with a
shared counter + AIOPQUIC_RX_LOG=1 one-shot stderr (libc stdio
holds a global lock and stalls the picoquic worker under load).

### WT first-touch deduplication (`h3wt_callback.h`)

WT_NEW_STREAM events were being emitted on every `post_data`
callback (~104 events per real stream at 60 objs/stream). picoquic's
h3zero only auto-increments `stream_ctx->post_received` for
POST-method requests (`h3zero_common.c:1350: if (is_post)`), NOT
for WebTransport path callbacks. We now own this field as a
first-touch sentinel and set it ourselves after pushing
WT_NEW_STREAM. Same fix in `post_data` and `post_fin`.

Throughput impact (`bench_wt_split_writes_stress.py` 1000-stream
SP test): 373 → 1,130 Mbps (+200%, the win was wasted CPU on racing
collectors spawned per duplicate event).

### `max_data` plumbed through to picoquic transport parameters

`QuicConfiguration.max_data` (default 16 MiB) was unplumbed —
picoquic's compiled-in default of 1 MiB for `initial_max_data`
applied, and any MP-loopback workload >1 MiB had its sustained rate
capped at 1 MiB / RTT by the MAX_DATA roundtrip. Now passed via
`TransportContext.start(initial_max_data=...)` to `picoquic_tp_t`.

### WT Phase B: per-stream byte ring + drain-driven flow control

The pre-0.3.0 WT data-receive path malloc'd+memcpy'd inline into
SPSC ring entries and returned 0 to h3zero — picoquic ACKed the
bytes immediately regardless of the consumer's drain rate. With a
slow consumer the publisher's MAX_STREAM_DATA window kept opening,
the kernel UDP socket buffer filled, and packets dropped on the
wire (visible as thousands of missing streams at sustained 1+ Gbps
in aiomoqt mp-loopback).

This release migrates WT RX to the same architecture raw QUIC has
always used:

1. Per-stream `aiopquic_stream_ctx_t` side-table in each WT session
   (open-addressed hash table, capacity 4096, auto-resize at 50%
   load, hot-slot cache for sequential access). h3zero owns the
   stream-ctx slot picoquic provides, so we can't attach via
   `picoquic_set_app_stream_ctx`; the hash table works around that
   while keeping lookup O(1) regardless of total streams seen.
2. `post_data` pushes bytes into `sc->rx`. First-touch opts into
   app-driven flow control (`picoquic_set_app_flow_control` +
   initial `picoquic_open_flow_control`); subsequent callbacks
   extend MAX_STREAM_DATA proportional to `consumed` (hysteresis:
   extend when consumed + advertise exceeds current credit +
   advertise/4 — same as raw QUIC).
3. SPSC events carry a borrowed pointer to the per-stream sc
   (`data_buf=sc`, `data_length=0`) — new `spsc_ring_push_borrowed`
   variant; `spsc_ring_pop` only frees `data_buf` when
   `data_length > 0`.
4. Cython `drain_rx` recognizes the WT_STREAM_DATA / WT_STREAM_FIN
   borrowed-pointer events: pop bytes from `sc->rx`,
   atomic-increment `consumed`. The worker reads `consumed` in the
   next callback and extends the window.

Result: slow consumer → ring fills → no extension → publisher
window exhausts → publisher stops sending → backpressure all the
way to TX pacing. No UDP-buffer-overrun loss possible.

### New stress tests (`tests/bench/bench_wt_split_writes_stress.py`)

- SP and MP variants of the aiomoqt-shape WT split-write pattern
  (5B header + K × 1024B objects per stream + FIN, at high
  stream-churn rate).
- Concurrent-writers MP variant (P=2/4/8 asyncio tasks sharing one
  WT session) mirrors `PublishedTrack._generate_subgroup`.
- Sustained-duration MP variant runs at a target rate for a fixed
  wall-clock window. Holds **1 Gbps × 20s × P=2 with 40,670
  streams byte-perfect**.

### Verification matrix (this release)

Pre-fix vs post-fix on aiomoqt mp-loopback over WT:

| Rate (Mbps) | parse fails (pre) | parse fails (post) |
|---|---|---|
| 250  | 1-2 per run | **0** |
| 500  | 2          | **0** |
| 1000 | 4063       | **0** |
| 1500 | 7130       | **0** |
| 2000 | many       | **0** |

aiopquic stress suite 27/27 PASS (10 SP/MP WT + 7 raw-QUIC
split-write + 3 sustained-1Gbps + 7 concurrent-writers). aiopquic
unit suite 99/99.

### Known limit (deferred)

Per-stream sc allocated in WT Phase B is not yet reclaimed on
FIN/RESET — bounded for bench runs (~40K × ring-bytes fits in RAM)
but long-running sessions will leak. Reap-on-FIN needs
worker/consumer ref-counting; deliberately scoped out to keep the
byte-flow correctness change isolated.

## v0.2.7 (2026-05-07)

### sim_link_bench: protocol-only throughput reference

New standalone C bench at `tests/bench/sim_link/` that drives two
`picoquic_quic_t` instances over `picoquictest_sim_link` — packets
routed in-process between them, no kernel UDP, no sockets, no
sendmsg/recvmsg syscalls. Isolates picoquic protocol CPU cost from
the kernel UDP-loopback wall.

On Ryzen 7 PRO 7840U / WSL2: 11.2 Gbps single-stream sustained
(30s steady-state). Compare to picoquic-over-UDP-loopback (2.18 Gbps
via `picoquicdemo -a perf`) and `aiopquic` highlevel (2.03 Gbps);
the gap is the kernel sendmsg-rate ceiling, not picoquic.

Build: `./tests/bench/sim_link/build.sh` after `./build_picoquic.sh`.

### README: corrected loopback-ceiling analysis

Earlier README framing claimed kernel UDP loopback was the dominant
wall ("5× drop"). That was wrong. iperf3 baseline shows kernel UDP
loopback at QUIC MTU (1,400 B) is **3.15 Gbps** — bandwidth scales
cleanly with datagram size up to 32 KiB at 33+ Gbps. The wall at
QUIC MTU is the per-syscall sendmsg rate (~280 K/s), not bandwidth.

Updated Performance section with the iperf3 anchor, full layer
breakdown (raw UDP / picoquicdemo / aiopquic lowlevel / aiopquic
highlevel / sim_link), and notes that QUIC-over-loopback at MTU
landing at 64-74% of UDP ceiling is normal QUIC overhead, not a
defect to chase.

## v0.2.6 (2026-05-07)

### Bench: `--duration` pytest option for opt-in benches

Added a `--duration` flag to the bench pytest config (default 30.0s).
The new `bench_duration` fixture exposes it to benches that opt in.

Wired into `bench_baselines_highlevel.py` and `bench_baselines_lowlevel.py`,
which previously used a hardcoded `[30.0]` parametrize. Other benches
that intentionally compare multiple windows (e.g. `bench_small_object_rate`
uses `[2.0, 5.0]`, `bench_throughput_pullmodel` uses `[1.0, 5.0]`)
keep their own parametrize lists.

Background: short-window microbenches inflate sustained-rate numbers
3–10× from warmup transients. A run of `bench_stream_churn_highlevel`
showed the same `4o-256B` parametrize jumping from 823 Mbps at 100
streams down to 305 Mbps at 1000 streams — only the longer window
converged to the true sustained rate. The `--duration` knob lets
qualifying runs hold the measurement window long enough for
convergence without rebuilding fixed-N benches.

Library API unchanged.

## v0.2.5 (2026-05-07)

### Concurrent WT `create_stream` correctness fix

`WebTransportSession.create_stream()` previously serialized
concurrent callers via `asyncio.shield(self._pending_create)` with a
single-slot pending future. The pattern is racy with three or more
concurrent callers: when the first response arrives, the second
caller wakes and installs a new `_pending_create` future, but a
third (also waking from the same shield) overwrites it with its
own future before the second's response lands. The second's
`wait_for` then times out after 5s, dropping the stream.

Symptom in aiomoqt: `PublishedTrack` with `num_subgroups=P > 2`
silently drops `P − 2` subgroups under load — observed transmit
rate is `target × 2 / P` instead of `target`.

Replaced the single-slot design with a FIFO `deque` of pending
futures. Each caller appends its own future and awaits it
individually. The `WT_STREAM_CREATED` handler `popleft`'s and
resolves. Picoquic processes the TX ring serially and emits
responses in the same order, so 1:1 pairing is correct.

No locks added — single-threaded asyncio + SPSC ring ordering is
sufficient. Per-stream cost: same big-O as before (one future
allocation, one deque op). Concurrent open path is now actually
faster, since the old shield path added an extra context switch
per waiter that the deque path skips.

`SESSION_CLOSED` also fails any still-pending creates with a
`WebTransportError` so callers don't sit on the 5s timeout.

## v0.2.4 (2026-05-07)

Two correctness fixes upstream from us, plus README cleanup.

### Picoquic upstream double-close fix

aiopquic 0.2.2 shipped a TX_CLOSE state guard that filtered
`picoquic_close()` calls when the cnx was already in a terminal
state. That worked around a fall-through in `picoquic_close_ex`
which set `ret = -1` for the already-closed branch but still ran
`picoquic_reinsert_by_wake_time`, manipulating wake-list state that
had been cleaned up at the original close — UAF on the worker
thread.

picoquic [#2097](https://github.com/private-octopus/picoquic/pull/2097)
fixes this at the source: wraps the side effects in `if (ret == 0)`
and adds an `ecdc_double_close_test` that drives a real cnx through
close and verifies a second `picoquic_close()` is a safe no-op.

This release pins the picoquic submodule to that PR's HEAD
(`a9e58d8e`) and removes our TX_CLOSE state guard. Verified end-to-
end: 0 segfaults in 100 runs of the aiomoqt full pytest stress that
previously hit at ~15% rate on the original release wheel.

### WebTransport empty-path normalization

`MOQTServer(path="")` against a client connecting to root used to
fail WT CONNECT with code 2. picoquic's path table is exact-match
(no default route); the server-side empty path didn't match the
client's HTTP/3 default `:path: /`. This release normalizes at the
Cython layer:

  - Server-side empty `wt_path` → `"*"` — picoquic's wildcard match
    fallback (PR #2085, already in our pin) — accepts any client
    path.
  - Client-side empty `path` → `"/"` — HTTP/3 root request semantics
    (RFC 9114 §4.3.1).

Consumers can pass `path=""` or omit it on either side and have
WebTransport CONNECT route correctly without thinking about
picoquic path-match rules. aiopquic 0.2.2's helper-only
normalization (`serve_webtransport` / `connect_webtransport`)
moved down to `_transport.pyx` so direct class users (e.g.
aiomoqt's `MOQTSessionWTClient`) get the fix automatically.

### README

Refreshed to reflect current state: wheels-first install, real perf
table (lowlevel + highlevel + multi-stream + stream churn) on the
test host, drops stale "Python 3.14+ required" / "Source build only"
limits, accurate datagram-support note (QUIC datagrams TX/RX, WT
datagram TX deferred), `uv pip install` examples, TODO list updated.


## v0.2.3 (2026-05-07)

Wheel-build perf release. Closes the ~30% throughput / ~36× p50
latency gap between the manylinux wheel and locally-built artifacts
on AMD Ryzen.

### Change

Switched the Linux wheel base image from `manylinux_2_28` (RHEL 8 /
OpenSSL 1.1.1k) to `manylinux_2_34` (RHEL 9 / OpenSSL 3.5.1).
RHEL 8's OpenSSL 1.1.1k FIPS build routes through crypto-policies
+ FIPS-provider overhead that takes a slower ASM path on Ryzen even
with `AESNI_ASM` / `GHASH_ASM` / `X25519_ASM` compile-time defines
present. OpenSSL 3.x doesn't have this overhead. The manylinux
container's gcc version (14.2.1) was previously suspected but ruled
out via A/B test: gcc-toolset-11 in `_2_28` produced even slower
wheels (148K obj/s @ 1K vs 185K with default gcc 14).

### Verification

30s sustained `bench_baselines_lowlevel` 1K loopback, AMD Ryzen,
WSL2, Python 3.14:

| metric              | 0.2.2 wheel | 0.2.3 wheel | local source |
|---------------------|-------------|-------------|--------------|
| obj/s               | 185,712     | 278,061     | 250,391      |
| Mbps                | 1,521       | 2,278       | 2,051        |
| latency floor µs    | (n/a)       | 11          | 12           |
| latency p50 µs      | 5,478       | 107         | 150          |
| latency p99 µs      | (n/a)       | 886         | 1,774        |
| latency max µs      | (n/a)       | 6,058       | 14,502       |

AB7 stream-object stress: 13/13 byte-perfect.
AB8 stream-churn: 10/10 byte-perfect.
AB9 concurrent streams: 11/11 byte-perfect, peak 4,623 Mbps at
P=64 × 16 KiB.

### Compatibility trade-off

Wheel compatibility narrows from glibc 2.28 (RHEL 8 / Ubuntu 20.04)
to glibc 2.34 (RHEL 9 / Ubuntu 22.04). Older Linux systems install
via sdist (no behavioral change for them). Apple Silicon macOS
wheels are unchanged.

### Build configuration

- `[tool.cibuildwheel.linux.environment]` block pins
  `CFLAGS=-O3 -fno-strict-overflow -fPIC` and
  `PICOQUIC_C_FLAGS=-O3 -DNDEBUG`.
- `build_picoquic.sh` honors `PICOQUIC_C_FLAGS` via
  `-DCMAKE_C_FLAGS_RELEASE=...` for picoquic + picotls compile.

All 0.2.0 / 0.2.1 / 0.2.2 byte-conservation guarantees preserved.
Pull model unchanged. No source-code changes outside build config.


## v0.2.2 (2026-05-06)

Stability release. Closes the close-time segfault that survived 0.2.1
on full integration matrices (e.g. aiomoqt's pytest suite). 100/100
clean across the new aiomoqt regression workload (was 15/100 on 0.2.1
release wheel, 6/100 after the picoquic upstream perf bump alone).

### Fix

**Double-close race on `picoquic_close()`.** Pattern: peer-initiated
`CONNECTION_CLOSE` arrives at the worker; our `aiopquic_stream_cb`
queues an `_EVT_CLOSE` to the RX SPSC ring; **before the asyncio
thread drains and sets `self._closed = True`**, application code
(typically a test fixture's `finally:` clause) calls
`QuicConnection.close()` which pushes a `_TX_CLOSE` event. The worker
drains the `_TX_CLOSE` and calls `picoquic_close()` on a cnx whose
state is already `picoquic_state_disconnected`. picoquic's
`picoquic_close_ex` (sender.c) sets `ret = -1` for the already-closed
branch but **falls through** to `picoquic_reinsert_by_wake_time`,
which manipulates wake-list state cleaned up at the original close.
UAF / inconsistent-list-pointer crash on the worker thread.

The fix lives in our TX_CLOSE handler ([callback.h](src/aiopquic/_binding/c/callback.h)):
filter out the call when cnx state is already terminal.

```c
case SPSC_EVT_TX_CLOSE: {
    picoquic_state_enum st = picoquic_get_cnx_state(cnx);
    if (st < picoquic_state_disconnecting) {
        picoquic_close(cnx, entry->error_code);
    }
    spsc_ring_pop(ctx->tx_ring);
    break;
}
```

Filed picoquic upstream issue suggesting `picoquic_close_ex` should
early-return on the already-closed branch.

### Other changes

- **picoquic submodule bumped** to `f54239a3` (upstream master HEAD as
  of 2026-05-04). Pulls in #2095 — "perf: split due-now connections
  out of the wake tree" — independently reduced segfault rate from
  15% to 6% by tightening the worker-loop timing window. Also
  includes:
  - #2092 RFC 9000 fixes
  - #2086 WebTransport authority exposure
  - #2085 wildcard `*` path matcher for WebTransport CONNECT
  - #2052 unidirectional stream leak fix (relevant to subgroup-heavy
    workloads)

- **`engine.close()` ordering fix** ([connection.py](src/aiopquic/quic/connection.py)):
  stop the transport (which joins the worker and runs `picoquic_free`,
  firing close callbacks while Python state is alive) before clearing
  `self._connections` / `self._protocols`. The prior order risked
  Python-side cnx wrappers being GC'd before picoquic_free's per-cnx
  close callbacks fired. Defensive correctness; not load-bearing for
  this segfault but the right invariant.

- **WebTransport empty-path normalization** ([webtransport.py](src/aiopquic/asyncio/webtransport.py)):
  `path == ""` is now normalized to `"/"` in both `serve_webtransport`
  and `connect_webtransport`. picoquic's path table is exact-match
  with no default route, while HTTP/3 clients send `:path: /` for
  root requests (RFC 9114 §4.3.1). Prior behavior: empty-path setups
  silently failed CONNECT with `code=2`.

### New regression benches

- `tests/bench/bench_stream_churn_highlevel.py` — many short-lived
  uni streams, each with N small objects + FIN, byte-verified. 10/10
  cases pass; peak 8,675 streams/s at 500-stream churn (1 KiB × 16
  objs each).
- `tests/bench/bench_concurrent_streams_highlevel.py` — N parallel
  uni streams on one cnx, round-robin object dispatch, byte-verified.
  11/11 cases pass; peak 3,141 Mbps at P=64 × 16 KiB.
- `bench_baselines_highlevel.py` `HIGHLEVEL_MIN_MBPS` floor locked at
  1500 / 1900 / 1900 Mbps (1K / 4K / 16K) — ~80% of measured.

### Verification

- 100x aiomoqt full pytest under release-equivalent build (`-O3 -g`):
  0 segfaults, 0 byte-conservation failures across all 13 cases of
  AB7 stream-object stress, 10/10 AB8, 11/11 AB9.
- Perf preserved: 1 KiB single-stream sustained throughput within
  noise of v0.2.1 baseline (302,786 obj/s @ 2,480 Mbps vs prior 305K
  @ 2,499 Mbps). picoquic #2095 should also help multi-cnx workloads
  on the worker hot path; not visible in single-cnx benches.

All 0.2.0 / 0.2.1 byte-conservation guarantees preserved. Pull model
unchanged.


## v0.2.1 (2026-05-05)

Stability + performance fix release. Targets an intermittent segfault
seen under sustained `QuicConnection.send_stream_data` stress in 0.2.0.

### Highlights

- **Segfault under sustained `send_stream_data` closed.** Reproducer
  (extended object-stress matrix, 13 cases × 5 back-to-back runs)
  was reliably triggering a segfault on 0.2.0; runs 65/65 byte-perfect
  on 0.2.1.
- **Latency win:** lowlevel 1 KiB p99 latency **−62%** (3,689 µs →
  1,387 µs). Smaller per-stream cache footprint.
- **Throughput win:** highlevel 1 KiB throughput **+6.1%** (215K →
  228K obj/s). Wrapper cost (highlevel/lowlevel) improved from 73%
  to 78%.
- All 0.2.0 byte-conservation guarantees preserved.

### Changes

**Combined Cython send-data fast path.** New entry
`stream_ctx_send_data` collapses 5 Python↔Cython transitions per
send (`ensure_tx` + `get_tx` + `free_check` + `push` + `set_fin`)
into 1. Atomic from Python's perspective: ring full returns 0, no
partial commit, caller safely retries the same buffer. Pull model
unchanged. `QuicConnection.send_stream_data` rewired to use it.

**RX ring sized 1× the advertised window (was 2×).** Audit
confirmed picoquic gates auto-extend on
`!stream->use_app_flow_control` (`picoquic/frames.c:4638`); the
opt-in inside the first stream_data callback closes the auto-extend
path before any frame can ship out. The previous 2× headroom was
unnecessary memory traffic + cache footprint per stream. Matches
the canonical picoquic flow-control pattern
(`picoquictest/flow_control_test.c`). RX ring overflow remains a
hard error — the spec-correct response to a peer that exceeds the
advertised window is `FLOW_CONTROL_ERROR` connection close.

### Why the segfault closed (hypothesis)

The two changes together narrowed the per-call worker-thread race
window: fewer Cython entries per send (fewer GIL acquire/release
cycles for the picoquic worker to race against ctx state) and half
the per-stream memory pressure (faster ctx-cleanup, smaller
allocator footprint). The underlying lifecycle race (Landing C
UAF suspect) may still exist in principle; empirically, 65/65 cases
pass across 5 back-to-back runs of the same matrix that segfaulted
on 0.2.0.

### New benches

- `tests/bench/bench_baselines_lowlevel.py` (renamed) — 30s
  steady-state SPSC-direct baseline, the transport-layer ceiling.
- `tests/bench/bench_baselines_highlevel.py` — 30s steady-state
  baseline through `QuicConnection.send_stream_data`, the path
  client libraries (aiomoqt) actually use. Gap between the two
  quantifies wrapper cost; tracked separately so transport vs
  wrapper regressions stay distinguishable.
- `tests/bench/bench_stream_object_stress.py` — high-level API,
  byte-verifying, varying obj sizes (64 B – 256 KiB) and rates.
  This is the segfault reproducer that closed on 0.2.1.


## v0.2.0 (2026-05-04)

First high-performance release. Transport rewrite around a canonical
pull-model that puts byte conservation, real backpressure, and
spec-compliant flow control on solid ground.

### Highlights

- **2.5 Gbps sustained** loopback throughput (single stream)
- **~300,000 obj/sec at 1 KiB** with sub-ms p50 latency
- **Latency floor:** 52 µs single-object round-trip (1 KiB)
- **0 byte corruption** across 1.47 million objects in CI bench
- **End-to-end backpressure**: peer's send rate clamps to consumer
  drain rate via MAX_STREAM_DATA — no silent drops, no ring overflow
  for spec-compliant peers
- Cross-stack interop validated against qh3 (1, 10, 100 MiB transfers,
  byte-CRC matched)

Full numbers: [`tests/bench/RESULTS.md`](tests/bench/RESULTS.md).

### Transport rewrite

**Pull-model TX path.** The producer pushes bytes into a per-stream
ring (`aiopquic_stream_buf_t`); picoquic pulls at wire rate via the
`prepare_to_send` callback. `QuicConnection.send_stream_data` raises
`BufferError` when the ring is full, giving callers real backpressure
instead of unbounded queuing.

**Per-stream RX byte ring (Landing A).** Replaces the previous
"push bytes through the SPSC RX ring; drop on full" path that could
silently lose bytes under high-rate sustained delivery. Now: bytes
land in a per-stream byte ring synchronously inside picoquic's
`stream_data` callback (matching the picoquic-sample idiom). The
SPSC ring carries event metadata only — never bytes — so it can no
longer drop payload.

**MAX_STREAM_DATA backpressure (Landing B).** Worker-thread
side-effect: as the consumer drains bytes (atomically advancing
`sc->rx_consumed`), the picoquic worker reads it on the next
`stream_data` callback and calls `picoquic_open_flow_control` to
extend the peer's send window. Hysteresis at 1/4 of the advertised
window keeps MAX_STREAM_DATA frame rate bounded.

**Per-stream wrapper + connection-close cleanup (Landing C).**
`aiopquic_stream_ctx_t` wraps both TX and RX rings + flow-control
state; bound to picoquic's app_stream_ctx slot for both directions.
Wrappers freed at connection close — bounded leak per cnx instead
of leak-until-process-exit.

**Ring sized to FC window with safety headroom.** The configured
`QuicConfiguration.max_stream_data` is advertised verbatim at
handshake; the physical RX ring is allocated at `2 * advertised` to
guarantee a spec-compliant peer can never overrun the buffer even
during initial flow-control transient races.

### Public API additions

- `QuicConfiguration.max_stream_data` — peer-advertised
  flow-control window AND the per-stream RX byte ring sizing knob.
  Default 1 MiB advertised / 2 MiB physical.
- `QuicConfiguration.congestion_control_algorithm` — `"newreno"`
  (default), `"cubic"`, `"bbr"`, `"bbr1"`, `"prague"`, `"dcubic"`,
  `"fast"`. Wraps `picoquic_set_default_congestion_algorithm_by_name`.
- `QuicConfiguration.secrets_log_file` — NSS Key Log Format file
  for Wireshark TLS decryption. Honors `SSLKEYLOGFILE` env var.
- `QuicConnection.get_stream_buf_stats(stream_id)` — `(pushed,
  popped, push_hash, pop_hash)` for byte-conservation diagnostics
  (push/pop hashes populated when `AIOPQUIC_TX_HASH=1`).

### Tests + benches

- 91/91 transport tests pass.
- New `tests/interop/` cross-stack harness against qh3 (CI),
  with skeletons + build instructions for ngtcp2 and s2n-quic
  (local-only).
- New `tests/bench/`:
  - `bench_throughput_pullmodel.py` — sustained 2.5 Gbps with
    integrity verification.
  - `bench_small_object_rate.py` — 1/4/16 KiB objects/sec at line rate.
  - `bench_latency_floor.py` — single-shot RTT, sub-saturation
    sustained latency, latency-vs-rate sweep (finds bufferbloat knee).
  - `bench_backpressure.py` — proves MAX_STREAM_DATA clamps sender
    to consumer rate end-to-end with zero ring overflow.
- `tests/bench/RESULTS.md` — reference numbers + reproduction
  commands.

### Distribution

- **Wheels:** manylinux_2_28 x86_64, macOS 11.0+ x86_64, macOS 11.0+
  arm64. Built via cibuildwheel.
- **sdist:** universal source distribution as fallback for any
  platform without a published wheel (BSD family, exotic Linux,
  etc.).
- Python 3.14+.

### Removed / not-yet

- Drop-in compatibility with aioquic / qh3: NOT a goal. We share
  similar shapes (`QuicConfiguration`, `QuicConnection`,
  `connect()` / `serve()`, event types) but `send_stream_data`
  raises `BufferError` on backpressure (aioquic does not), and our
  flow-control sizing semantics differ.
- Free-threaded Python 3.14t: deferred pending producer-side
  locking audit.
- Per-stream wrapper cleanup before connection close: deferred
  (bounded leak per cnx until then).

### Changelog of recent commits

- `e007360` README: aioquic/qh3 ordering
- `04ba0f6` README + __init__: honest framing
- `fb3dcfa` setup.py: auto-detect Homebrew openssl@3 / openssl@1.1
- `f87a5cb` setup.py: skip picoquic-built check for sdist commands
- `be7ff0e` cibuildwheel: bump to v3.1.4 (Python 3.14 support)
- `659de95` Wheels dry-run workflow
- `ffcfe54` v0.2.0: bump version + wheel build matrix
- `212275f` RESULTS.md: refresh numbers
- `e31f6db` Stable RX path: 2x physical ring + handshake-time MAX_STREAM_DATA TP
- `43ef344` Add tests/bench/RESULTS.md
- `d281355` Latency-floor microbenches
- `a9a6381` Strip RX trace instrumentation; add small-object bench
- `1744222` Landing C: connection-close cleanup of per-stream wrappers
- `d904614` Landing B: MAX_STREAM_DATA backpressure + ring sizing + CC selector
- `3ca3b20` Landing A: per-stream RX byte ring + stream_ctx wrapper
- `390f856` interop cross-stack test harness
- `bb52dcd` pull-model TX foundation
