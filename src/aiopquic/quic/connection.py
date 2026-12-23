"""QUIC connection — matches qh3.quic.connection API.

Wraps TransportContext (Cython/picoquic) and translates SPSC ring
events into QuicEvent objects that match qh3's event interface.
"""

import asyncio
import logging
import os
from collections import deque
from enum import IntEnum

from aiopquic.exceptions import StreamRingFull

logger = logging.getLogger(__name__)


def route_batch(events, route) -> None:
    """Route one drained batch. An exception from one event's handler is
    logged and the rest of the batch still arrives; the batch is already
    off the ring, so nothing would replay it."""
    for ev in events:
        try:
            route(ev)
        except Exception:
            logger.exception("event type %s dropped by its handler", ev[0])


# One RX wake routes at most RX_DRAIN_WORK events that carry work; teardown
# entries ride along uncounted, up to RX_DRAIN_MAX_ENTRIES in all, so stream
# release keeps pace with a busy loop without widening each wake's work.
RX_DRAIN_WORK = 256
RX_DRAIN_MAX_ENTRIES = 8192


def drain_and_route(transport, route) -> None:
    """Drain one batch in ring order and route it. The stream contexts the
    batch names stay alive until every event of it has been routed."""
    try:
        route_batch(transport.drain_rx(RX_DRAIN_WORK, RX_DRAIN_MAX_ENTRIES), route)
    finally:
        transport.release_batch()

from .configuration import (
    QuicConfiguration, _client_auth, _server_configuration, _verifies_server,
)
from .events import (
    QuicEvent, HandshakeCompleted, ConnectionTerminated,
    ProtocolNegotiated, StreamDataReceived, StreamReset,
    StopSendingReceived, DatagramFrameReceived, PathMtuChanged,
)
from aiopquic._binding._transport import (
    TransportContext,
    FANOUT_GONE, FANOUT_QUIC_DATAGRAM, FANOUT_QUIC_STREAM, FANOUT_TOO_LARGE,
    dgram_ring_mark_closed, stream_ctx_mark_gone,
    tx_data_bytes_queued,
    stream_buf_create, stream_buf_destroy,
    stream_buf_push, stream_buf_used, stream_buf_free, stream_buf_set_fin,
    stream_buf_stats,
    stream_buf_pop_to_bytes,
    stream_ctx_create, stream_ctx_destroy,
    stream_ctx_ensure_tx, stream_ctx_ensure_rx,
    stream_ctx_get_tx, stream_ctx_get_rx,
    stream_ctx_rx_consumed,
    stream_ctx_send_data,
)


# Per-stream send-ring capacity for the PULL-model send path.
# 1 MiB gives ~5-10ms of in-flight data at 1-2 Gbps which is enough
# pipelining headroom without unbounded queueing. Power of two required.
# Per-stream sc->tx data-ring capacity (bytes). Fallback default when
# the QuicConnection's configuration does not override via
# QuicConfiguration.stream_ring_cap. Hard cap on bytes Python may push
# to a single stream's send queue before send_stream_data raises
# BufferError. Preserves QUIC per-stream independence (HOLB-free
# backpressure): a slow stream parks ITS producer only, not others.
_STREAM_RING_CAP = 1 << 20

# SPSC event type constants (must match spsc_ring.h)
_EVT_STREAM_DATA = 0
_EVT_STREAM_FIN = 1
_EVT_STREAM_RESET = 2
_EVT_STOP_SENDING = 3
_EVT_CLOSE = 4
_CLOSE_LOCAL = 0x80  # AIOPQUIC_CLOSE_LOCAL in spsc_ring.h
_EVT_APP_CLOSE = 5
_EVT_READY = 6
_EVT_ALMOST_READY = 7
_EVT_DATAGRAM = 8
_EVT_DATAGRAM_ACKED = 9
_EVT_DATAGRAM_LOST = 10
_EVT_STREAM_TX_DRAINED = 15
_EVT_STREAM_DESTROY = 17
_EVT_DATAGRAM_TX_DRAINED = 19
_EVT_CNX_STACK = 20
_EVT_CNX_DELETED = 22
_EVT_PATH_MTU_CHANGED = 23


def _path_mtu_changed(path_id: int, code: int) -> PathMtuChanged:
    """PathMtuChanged from SPSC_EVT_PATH_MTU_CHANGED's fields."""
    return PathMtuChanged(send_mtu=code & 0xFFFF,
                          previous_send_mtu=(code >> 16) & 0xFFFF,
                          path_id=path_id, changes=code >> 32)


# TX event types
_TX_STREAM_DATA = 128
_TX_STREAM_FIN = 129
_TX_CLOSE = 131
_TX_STREAM_RESET = 132
_TX_STOP_SENDING = 133
_TX_MARK_ACTIVE = 134
_TX_CONNECT = 135


class QuicErrorCode(IntEnum):
    NO_ERROR = 0x0
    INTERNAL_ERROR = 0x1
    CONNECTION_REFUSED = 0x2
    FLOW_CONTROL_ERROR = 0x3
    STREAM_LIMIT_ERROR = 0x4
    STREAM_STATE_ERROR = 0x5
    FINAL_SIZE_ERROR = 0x6
    FRAME_ENCODING_ERROR = 0x7
    TRANSPORT_PARAMETER_ERROR = 0x8
    CONNECTION_ID_LIMIT_ERROR = 0x9
    PROTOCOL_VIOLATION = 0xA
    INVALID_TOKEN = 0xB
    APPLICATION_ERROR = 0xC
    CRYPTO_BUFFER_EXCEEDED = 0xD
    KEY_UPDATE_ERROR = 0xE
    AEAD_LIMIT_REACHED = 0xF
    VERSION_NEGOTIATION_ERROR = 0x11
    CRYPTO_ERROR = 0x100


def stream_is_unidirectional(stream_id: int) -> bool:
    """Returns True if the stream is unidirectional (bit 1 set)."""
    return bool(stream_id & 2)


class QuicConnection:
    """QUIC connection wrapping picoquic via TransportContext.

    Presents the same public API as qh3.quic.connection.QuicConnection
    so that higher layers (H3Connection, aiomoqt) can use it unchanged.

    Three construction modes:
    - Client / standalone: QuicConnection(configuration=cfg). Owns its
      own TransportContext; calls _start_transport() then connect().
    - Engine-spawned (server side): QuicConnection(configuration=cfg,
      engine=engine, cnx_ptr=cnx). Shares engine's transport; cnx_ptr
      is the transport's handle for this peer. Engine routes events
      to this connection's _events queue; no own drain.
    - Client on a shared engine: QuicConnection(configuration=cfg,
      engine=engine), then connect(). As above, but it learns its cnx
      from the first event routed to it.
    """

    def __init__(self, *, configuration: QuicConfiguration,
                 engine: "QuicEngine | None" = None,
                 cnx_ptr: int = 0):
        self._configuration = configuration
        self._engine = engine
        if engine is not None:
            # Engine-spawned: share engine's transport, no own drain
            self._transport = engine._transport
            self._cnx_ptr = cnx_ptr
            self._connected = cnx_ptr != 0
            self._closed = False
        else:
            self._transport: TransportContext | None = None
            self._cnx_ptr = 0
            self._connected = False
            self._closed = False
        # One ConnectionTerminated: an application close is followed by close.
        self._terminated = False
        # deque, not list: next_event() pops from the head per event
        # while the consumer parses — list.pop(0) is O(n) memmove,
        # which under a receive backlog turns consumption quadratic
        # (434K-entry list measured 15s+ delivery latency and a
        # GC/memmove death spiral on the 2-process subscriber).
        self._events: deque[QuicEvent] = deque()
        self._next_bidi_id: int = 0 if configuration.is_client else 1
        self._next_uni_id: int = 2 if configuration.is_client else 3
        # H3Connection compatibility
        self._quic_logger = None
        self._remote_max_datagram_frame_size = (
            configuration.max_datagram_frame_size
        )
        # Per-stream wrapper map. Each stream_ctx_t holds {tx, rx} byte
        # rings + RX flow-control state and is bound to picoquic's
        # app_stream_ctx slot. Lazy-created on first contact (TX from
        # send_stream_data, RX from picoquic stream_data callback).
        self._stream_ctxs: dict[int, int] = {}
        # Every context whose stream reference is still held: dropped on
        # STREAM_DESTROY (in the drain) for the one attached then, else by
        # _destroy_stream_ctxs on close. A reset or stop-sending detaches
        # picoquic's context, so a stream can get a second one the map
        # above never names.
        self._sc_owned: set[int] = set()
        # Streams _tx_backlog() sums: written and not yet FINed, and FINed
        # with bytes still queued (pruned once empty).
        self._tx_open: dict[int, int] = {}
        self._tx_fin: dict[int, int] = {}
        # Streams reset here or stopped by the peer, out of _stream_ctxs
        # until STREAM_DESTROY: stream_id -> sc. Writes to them raise.
        self._tx_gone: dict[int, int] = {}
        # Set once _destroy_stream_ctxs ran: an sc named by a later event
        # is no longer ours to adopt.
        self._stream_ctxs_dropped = False
        # Pull-model datagram TX: opaque record-ring pointer (lazy,
        # created on first send so stream-only connections pay nothing),
        # a mark-owed flag for the rare TX-event-ring-full case, and the
        # writer backpressure event (starts set = writable).
        self._dgram_ring: int = 0
        self._dgram_mark_owed: bool = False
        self._dgram_tx_drain_event = asyncio.Event()
        self._dgram_tx_drain_event.set()
        # Net per-datagram delivery signals from picoquic (spurious
        # losses are re-reported as acked by the C mapper). The only
        # loss visibility datagrams have — there are no stream resets
        # to infer it from.
        self._datagrams_acked: int = 0
        self._datagrams_lost: int = 0
        # Per-stream "sc->tx drained" events for event-driven TX
        # backpressure, created by get_tx_data_drain_event() and set on
        # SPSC_EVT_STREAM_TX_DRAINED; a drain nobody waits on creates none.
        self._stream_tx_drain_events: dict[int, asyncio.Event] = {}
        # Set once the worker has answered connect() (ALMOST_READY);
        # _create_failed when it could not create the cnx.
        self._created = asyncio.Event()
        self._create_failed = False
        if cnx_ptr != 0:
            self._created.set()

    @property
    def configuration(self) -> QuicConfiguration:
        return self._configuration

    @property
    def closed(self) -> bool:
        """True once this connection has seen close/app-close. The
        worker no longer drains TX rings; sends become no-ops, so
        callers in produce loops should stop writing."""
        return self._closed

    def _start_transport(self, port: int = 0) -> None:
        """Create and start the TransportContext."""
        if self._transport is not None:
            return
        cfg = self._configuration
        # SPSC event ring capacity: configurable via QuicConfiguration.
        # None defers to the Cython compile-time default. High-rate
        # stream-churn workloads (multi-Gbps with many short streams)
        # need this larger to avoid silent stream_data event drops on
        # the receiver side.
        if cfg.event_ring_capacity is not None:
            self._transport = TransportContext(
                ring_capacity=cfg.event_ring_capacity)
        else:
            self._transport = TransportContext()
        # SSLKEYLOGFILE env var as a fallback when configuration didn't
        # set secrets_log_file explicitly — matches the convention used
        # by curl, openssl s_client, and Chromium-based tooling.
        keylog = cfg.secrets_log_file or os.environ.get('SSLKEYLOGFILE')
        # Per-stream RX byte ring capacity matches the configured
        # max_stream_data window (spec-bound peer-allowed in-flight
        # maximum on a single stream). The C-side allocator rounds up
        # to a power of two internally — caller-side just passes the
        # configured window verbatim.
        self._transport.start(
            port=port,
            cert_file=cfg.certificate_file,
            key_file=cfg.private_key_file,
            # Single configured ALPN keeps the simple default_alpn path
            # (byte-identical to before). Multiple ALPNs switch to the
            # negotiation path: client offers the list (request_alpn_list),
            # server selects (alpn_select_fn) — both require default_alpn
            # NULL, which start() sets when alpn_list is given.
            alpn=(cfg.alpn_protocols[0]
                  if cfg.alpn_protocols and len(cfg.alpn_protocols) == 1
                  else None),
            alpn_list=(list(cfg.alpn_protocols)
                       if cfg.alpn_protocols and len(cfg.alpn_protocols) > 1
                       else None),
            is_client=cfg.is_client,
            verify_peer=_verifies_server(cfg),
            ca_file=getattr(cfg, 'cafile', None),
            key_exchange_groups=getattr(cfg, 'key_exchange_groups', None),
            idle_timeout_ms=int(cfg.idle_timeout * 1000),
            max_datagram_frame_size=(cfg.max_datagram_frame_size or 0),
            keylog_filename=keylog,
            rx_data_ring_cap=cfg.max_stream_data,
            congestion_control_algorithm=cfg.congestion_control_algorithm,
            congestion_control_options=cfg.congestion_control_options,
            packet_train_mode=cfg.packet_train_mode,
            initial_max_data=cfg.max_data,
            initial_max_streams_uni=getattr(cfg, 'max_streams_uni', 0) or 0,
            initial_max_streams_bidi=getattr(cfg, 'max_streams_bidi', 0) or 0,
            keep_alive_interval_ms=int((cfg.keep_alive_interval or 0)
                                        * 1000),
            socket_buffer_size=(cfg.socket_buffer_size or 0),
            qlog_dir=cfg.qlog_dir,
            cipher_suite=cfg.cipher_suite or 0,
            key_update_interval=cfg.key_update_interval or 0,
            ticket_file=cfg.session_ticket_file,
            ip_family=-1 if cfg.ip_family is None else cfg.ip_family,
            pmtud_policy=cfg.pmtud,
            mtu_max=getattr(cfg, 'mtu_max', None) or 0,
            path_refresh_interval=getattr(cfg, 'path_refresh_interval', None) or 0.0,
            reset_stream_at=getattr(cfg, 'reset_stream_at', True),
        )

    def connect(self, addr: tuple[str, int], now: float = 0.0) -> None:
        """Initiate a client connection to the given address."""
        if self._transport is None:
            self._start_transport(port=0)
        cfg = self._configuration
        host, port = addr
        self._transport.create_client_connection(
            host, port,
            sni=cfg.server_name or host,
            # Single ALPN: set it on the cnx (simple path). Multiple:
            # leave NULL so picoquic asks our request_alpn_list callback,
            # which offers the full list start() stashed on the bridge.
            alpn=(cfg.alpn_protocols[0]
                  if cfg.alpn_protocols and len(cfg.alpn_protocols) == 1
                  else None),
            desired_version=cfg.desired_version,
        )

    @property
    def eventfd(self) -> int:
        """File descriptor for asyncio add_reader() registration."""
        if self._transport is None:
            return -1
        return self._transport.eventfd

    @property
    def bytes_sent(self) -> int:
        """Cumulative bytes this cnx has placed on the wire (picoquic-
        accounting). Differs from bytes-queued: send_stream_data only
        appends to picoquic's per-stream send buffer; bytes_sent is
        the on-wire count after cwnd/pacing has done its work. As of the
        last worker snapshot."""
        if self._transport is None:
            return 0
        return self._transport.cnx_data_counters(self._cnx_ptr)[0]

    @property
    def bytes_received(self) -> int:
        """Cumulative bytes this cnx has received from the wire, as of the
        last worker snapshot."""
        if self._transport is None:
            return 0
        return self._transport.cnx_data_counters(self._cnx_ptr)[1]

    def _drain_and_convert(self) -> None:
        """Drain SPSC ring and convert to QuicEvent objects.

        Routes through the Cython `drain_rx_callback` so per-entry
        events are appended directly to `self._events` without the
        intermediate list-of-tuples that drain_rx() builds.
        """
        if self._transport is None:
            return
        self._transport.drain_rx_callback(
            self._handle_raw_event, RX_DRAIN_WORK, RX_DRAIN_MAX_ENTRIES)

    @property
    def peer_transport_parameters(self):
        """The remote side's negotiated transport parameters as a dict,
        or None before the handshake delivers them. Unknown/GREASE ids
        and wire order are not preserved (picoquic struct parse) — use
        qlog for those signals."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.transport_parameters(self._cnx_ptr)
        return None

    @property
    def local_transport_parameters(self):
        """This side's transport parameters as a dict (see peer_...)."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.transport_parameters(
                self._cnx_ptr, local=True)
        return None

    @property
    def connection_ids(self):
        """{'local', 'remote', 'initial'} connection IDs as bytes, or
        None when no live cnx. QUIC-LB / routable-CID detection."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.connection_ids(self._cnx_ptr)
        return None

    def peer_address(self) -> tuple[str, int] | None:
        """The peer's (host, port), e.g. ("127.0.0.1", 4433), or None
        before the connection is known or after it closes. An
        IPv4-mapped IPv6 address is returned as IPv4."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.peer_address(self._cnx_ptr)
        return None

    def peer_certificate(self, binary_form: bool = False) -> dict | bytes | None:
        """The client certificate this server verified, as
        ssl.SSLSocket.getpeercert(): a dict, or DER with binary_form=True.
        None when the client sent none or the server asks for none."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.peer_certificate(self._cnx_ptr, binary_form)
        return None

    def local_address(self) -> tuple[str, int] | None:
        """This side's (host, port) on the connection's path, as
        peer_address()."""
        if self._cnx_ptr and self._transport is not None:
            return self._transport.local_address(self._cnx_ptr)
        return None

    def _session_resumed(self, cnx_ptr) -> bool:
        """Whether this cnx's TLS handshake resumed a session."""
        ptr = cnx_ptr or self._cnx_ptr
        if ptr and self._transport is not None:
            return bool(self._transport.session_resumed(ptr))
        return False

    def _negotiated_alpn(self, cnx_ptr):
        """The ALPN TLS actually negotiated for this cnx, falling back
        to the first configured ALPN if picoquic can't report it.

        Reporting the configured `alpn_protocols[0]` was correct only
        while exactly one ALPN was offered; with a multi-version offer
        the first-offered protocol is not necessarily the one the peer
        selected, so the version derived from it would be wrong.
        """
        ptr = cnx_ptr or self._cnx_ptr
        if ptr and self._transport is not None:
            try:
                alpn = self._transport.get_negotiated_alpn(ptr)
                if alpn:
                    return alpn
            except Exception:
                pass
        # Fall back to the configured ALPN only when exactly one was
        # offered (then it is unambiguously the negotiated one). With a
        # multi-version offer, guessing alpn_protocols[0] could report the
        # wrong draft, so return None and let the caller decide.
        cfg = self._configuration
        if cfg.alpn_protocols and len(cfg.alpn_protocols) == 1:
            return cfg.alpn_protocols[0]
        return None

    def _handle_raw_event(self, evt_type, stream_id, data, is_fin,
                          error_code, cnx_ptr, _stream_ctx_ptr,
                          _sc_ptr) -> None:
        """Per-entry handler invoked from drain_rx_callback.

        For STREAM_DATA / STREAM_FIN events on streams owned by an
        aiopquic_stream_ctx_t wrapper, the Cython side has already
        popped bytes from the wrapper's RX ring into `data` AND
        atomically advanced sc->rx_consumed. The picoquic worker reads
        that counter on its next stream_data callback for the same
        stream and extends MAX_STREAM_DATA — backpressure is a side
        effect of worker packet processing, no Python dispatch needed.
        """
        if evt_type == _EVT_STREAM_DATA or evt_type == _EVT_STREAM_FIN:
            self._adopt_stream_ctx(stream_id, _stream_ctx_ptr)
            self._events.append(StreamDataReceived(
                stream_id=stream_id,
                data=data if data is not None else memoryview(b""),
                end_stream=(evt_type == _EVT_STREAM_FIN),
            ))
        elif evt_type == _EVT_STREAM_RESET:
            self._adopt_stream_ctx(stream_id, _stream_ctx_ptr)
            # Abnormal stream end (peer RESET_STREAM) — surface the code
            # so drop-under-load investigations see the actual reason
            # rather than inferring it from the relay's logs.
            logger.warning("stream %d reset by peer: error=%d",
                           stream_id, error_code)
            self._events.append(StreamReset(
                stream_id=stream_id,
                error_code=error_code,
            ))
        elif evt_type == _EVT_STOP_SENDING:
            self._adopt_stream_ctx(stream_id, _stream_ctx_ptr)
            stream_ctx_mark_gone(_stream_ctx_ptr)
            self._drop_stream_tx(stream_id)
            self._events.append(StopSendingReceived(
                stream_id=stream_id,
                error_code=error_code,
            ))
        elif evt_type == _EVT_CLOSE or evt_type == _EVT_APP_CLOSE:
            self._closed = True
            if not self._terminated:
                # The application sees the close as ConnectionTerminated.
                logger.debug("connection closed (%s): error=%d",
                             "local" if is_fin & _CLOSE_LOCAL
                             else "app" if evt_type == _EVT_APP_CLOSE
                             else "transport", error_code)
                self._append_terminated(evt_type, error_code, data, is_fin)
            # Wake any producer parked in send_stream_data_drained /
            # stream_write_drain waiting on per-stream or ring drain
            # events. After close the worker stops invoking drain
            # callbacks for this cnx, so without these explicit sets
            # the waiter would deadlock until process exit. Producer
            # wakes, loops, observes _closed and exits cleanly.
            for ev in self._stream_tx_drain_events.values():
                ev.set()
            ring_ev = getattr(self._transport, '_tx_event_ring_drain_event', None)
            if ring_ev is not None:
                ring_ev.set()
            # Events still queued for these streams hold their own
            # references.
            self._destroy_stream_ctxs()
            # Wake any parked datagram writer first so it observes
            # _closed instead of deadlocking.
            self._dgram_tx_drain_event.set()
            self._release_dgram_ring()
            # picoquic may already have freed the cnx_t. The accessors
            # read worker snapshots, never the cnx, and return empty
            # values for a zero ptr.
            self._cnx_ptr = 0
        elif evt_type == _EVT_READY:
            if cnx_ptr != 0:
                self._cnx_ptr = cnx_ptr
                self._connected = True
                self._created.set()
                alpn = self._negotiated_alpn(cnx_ptr)
                self._events.append(HandshakeCompleted(
                    alpn_protocol=alpn,
                    session_resumed=self._session_resumed(cnx_ptr),
                ))
                self._events.append(ProtocolNegotiated(
                    alpn_protocol=alpn,
                ))
        elif evt_type == _EVT_ALMOST_READY:
            if cnx_ptr != 0:
                self._cnx_ptr = cnx_ptr
                self._created.set()
            elif not self._created.is_set():
                self._fail_create("connection not created")
        elif evt_type == _EVT_DATAGRAM:
            self._events.append(DatagramFrameReceived(
                data=data if data is not None else memoryview(b""),
            ))
        elif evt_type == _EVT_STREAM_TX_DRAINED:
            # Picoquic worker drained sc->tx after Python had armed
            # tx_drain_pending. Wake the blocked writer.
            event = self._stream_tx_drain_events.get(stream_id)
            if event is not None:
                event.set()
        elif evt_type == _EVT_DATAGRAM_TX_DRAINED:
            # Worker popped a record from a ring that had a blocked
            # writer (edge-triggered via db->drain_pending).
            self._dgram_tx_drain_event.set()
            if self._dgram_mark_owed and self._dgram_ring and self._cnx_ptr:
                if self._transport.dgram_mark_ready(
                        self._cnx_ptr, self._dgram_ring) == 0:
                    self._dgram_mark_owed = False
        elif evt_type == _EVT_DATAGRAM_ACKED:
            self._datagrams_acked += 1
        elif evt_type == _EVT_DATAGRAM_LOST:
            self._datagrams_lost += 1
        elif evt_type == _EVT_PATH_MTU_CHANGED:
            self._events.append(_path_mtu_changed(stream_id, error_code))
        elif evt_type == _EVT_STREAM_DESTROY:
            # Stream fully retired by picoquic — drop our cached
            # pointer so the dict doesn't accumulate stale entries.
            # The drain drops the stream reference of the context named
            # here after this batch.
            stream_ctx_mark_gone(_stream_ctx_ptr)
            self._sc_owned.discard(_stream_ctx_ptr)
            self._drop_stream_tx(stream_id)
            self._tx_gone.pop(stream_id, None)

    def _drop_stream_tx(self, stream_id: int) -> None:
        """The stream takes no more writes: wake a producer parked on its
        drain Event, drop the Event, and take the stream out of the
        queued-bytes sum and of _stream_ctxs. Without the wake the producer
        holds an Event nothing will set again."""
        ev = self._stream_tx_drain_events.pop(stream_id, None)
        if ev is not None:
            ev.set()
        self._tx_open.pop(stream_id, None)
        self._tx_fin.pop(stream_id, None)
        sc = self._stream_ctxs.pop(stream_id, None)
        if sc is not None:
            self._tx_gone[stream_id] = sc

    def get_tx_data_drain_event(self, stream_id: int) -> asyncio.Event:
        """Return the asyncio.Event signalling that the picoquic
        worker has drained bytes from this stream's sc->tx after the
        ring was last reported full.

        Lazy-creates the Event on first reference. Caller pattern:
            event = quic.get_tx_data_drain_event(sid)
            event.clear()
            try:
                quic.send_stream_data(sid, data, end_stream)
            except BufferError:
                await event.wait()
                continue  # retry
        """
        event = self._stream_tx_drain_events.get(stream_id)
        if event is None:
            event = asyncio.Event()
            self._stream_tx_drain_events[stream_id] = event
        return event

    def tx_data_ring_used(self, stream_id: int) -> int:
        """Per-stream sc->tx bytes-in-flight — the load-bearing
        backpressure signal in the pull model.

        Returns the count of bytes currently queued in this stream's
        sc->tx ring waiting for the picoquic worker to pull them onto
        the wire. Companion of set_tx_data_drain_pending +
        get_tx_data_drain_event: read used → if over budget, arm the
        per-stream drain-pending flag and await the per-stream event.
        Unknown stream_id returns 0.

        Conceptually `used` is how full the per-stream byte pipe is
        between Python (producer) and picoquic (consumer):
          - bytes you've pushed via send_stream_data but not yet on
            the wire
          - drained monotonically by the worker; wake via the
            per-stream sc->tx drain event
          - cap_minus_used = headroom before next push raises
            BufferError
          - used / wire_rate ≈ latency this queue adds above wire RTT
        """
        sc_ptr = self._stream_ctxs.get(stream_id, 0)
        if not sc_ptr or self._transport is None:
            return 0
        return self._transport.tx_data_ring_used(sc_ptr)

    def _tx_backlog(self) -> int:
        """Bytes queued in this connection's stream rings, not yet pulled."""
        t = self._transport
        if t is None:
            return 0
        return t.tx_data_backlog(self._tx_open, self._tx_fin)

    def tx_sent_bytes(self, stream_id: int) -> int:
        """Cumulative bytes of this stream picoquic has taken from its TX
        ring into packets. Monotonic: a stream offset has left the ring
        once this exceeds it. 0 for a stream with no TX ring yet, or one
        already retired."""
        sc_ptr = self._stream_ctxs.get(stream_id, 0)
        if not sc_ptr or self._transport is None:
            return 0
        return self._transport.tx_data_ring_sent(sc_ptr)

    def set_tx_data_drain_pending(self, stream_id: int) -> None:
        """Arm the per-stream sc->tx_drain_pending flag so the next
        worker drain of this stream's sc->tx fires
        SPSC_EVT_STREAM_TX_DRAINED — even if sc->tx wasn't full.
        Pair with get_tx_data_drain_event(stream_id) for the canonical
        clear-arm-recheck-wait pattern against a byte budget below
        sc->tx full. No-op on unknown stream_id."""
        sc_ptr = self._stream_ctxs.get(stream_id, 0)
        if not sc_ptr or self._transport is None:
            return
        self._transport.set_tx_data_drain_pending(sc_ptr)

    def clear_tx_data_drain_pending(self, stream_id: int) -> None:
        """Clear the per-stream sc->tx_drain_pending flag. Use when
        the producer observed the byte budget cleared between arm and
        wait (the race-recovery branch of clear-arm-recheck-wait).
        No-op on unknown stream_id."""
        sc_ptr = self._stream_ctxs.get(stream_id, 0)
        if not sc_ptr or self._transport is None:
            return
        self._transport.clear_tx_data_drain_pending(sc_ptr)

    def path_quality(self, fresh: bool = False) -> dict:
        """Snapshot of picoquic path-quality metrics for this cnx.

        Returns a dict with cwnd (cwin), bytes_in_transit, smoothed
        rtt, pacing_rate, lost packet counts, bytes sent/received.
        The load-bearing CC + FC observability surface — use to
        detect BBR freeze (cwin flat + bytes_in_transit pegged at
        cwin for many RTT) or other CC pathologies without parsing
        qlog.

        With `path_refresh_interval` set, values are at most an interval
        old and `fresh=True` also asks for a new snapshot; see
        TransportContext.path_quality(). Returns empty dict if the cnx is
        not yet open or the transport is gone."""
        if self._cnx_ptr == 0 or self._transport is None:
            return {}
        return self._transport.path_quality(self._cnx_ptr, fresh)

    def tx_event_ring_fill(self) -> float:
        """Current TX event-ring fill ratio in [0.0, 1.0],
        connection-global, for backpressure-aware yielding from tight
        send loops.

        BufferError from `send_stream_data` is the hard backpressure
        signal — ring full, caller must await the drain event. This
        method is the soft signal: ratio of pending events to ring
        capacity. Callers can yield (e.g., `await asyncio.sleep(0)`)
        when the ratio exceeds a threshold to give the picoquic worker
        thread cycles to drain. Count-based yields starve the worker
        on fast Python paths (notably Linux with UDP GSO, where the
        Python side can outrun a single sendmsg-per-batch worker).
        """
        if self._transport is None:
            return 0.0
        cap = self._transport.tx_event_ring_capacity
        if not cap:
            return 0.0
        return self._transport.tx_event_ring_count / cap

    def _engine_closed(self) -> None:
        """The engine stopped under this connection: end it as a local
        close and wake parked writers. The worker is already joined."""
        self._closed = True
        self._append_terminated(_EVT_CLOSE, 0, b"engine closed", _CLOSE_LOCAL)
        for ev in self._stream_tx_drain_events.values():
            ev.set()
        self._dgram_tx_drain_event.set()
        self._destroy_stream_ctxs()
        self._release_dgram_ring()
        self._cnx_ptr = 0

    def _fail_create(self, reason: str) -> None:
        """The cnx was never created: end the connection as a local close."""
        self._create_failed = True
        self._closed = True
        self._append_terminated(_EVT_CLOSE, QuicErrorCode.INTERNAL_ERROR,
                                reason.encode(), _CLOSE_LOCAL)
        self._created.set()

    def _append_terminated(self, evt_type: int, error_code: int, data,
                           flags: int = 0) -> None:
        """frame_type None for an application close, else 0."""
        if self._terminated:
            return
        self._terminated = True
        text = bytes(data).decode("utf-8", "replace") if data is not None else ""
        if flags & _CLOSE_LOCAL:
            self._events.append(ConnectionTerminated(
                frame_type=0, local_error=error_code, local_reason=text))
            return
        self._events.append(ConnectionTerminated(
            error_code=error_code,
            frame_type=None if evt_type == _EVT_APP_CLOSE else 0,
            reason_phrase=text,
        ))

    def next_event(self) -> QuicEvent | None:
        """Dequeue next event from the connection.

        Drains the SPSC ring only when the local queue is EMPTY —
        consume-to-empty before re-ingesting. Draining on every call
        let the worker refill _events faster than the consumer parsed
        whenever wire-rate exceeded parse-rate, growing the queue
        without bound (each StreamDataReceived pins its chunk: ~4 GB
        measured on a 2-process subscriber). Bounding ingest to one
        drain batch per empty also lets the dormant FC chain engage:
        un-popped bytes stay in sc->rx, rx_consumed stalls, the worker
        stops extending MAX_STREAM_DATA, and the peer slows to the
        consumer's actual parse rate. No lost wakeups: the worker
        notifies the eventfd per push and clear_rx re-arms when
        entries remain after a drain."""
        if self._engine is None and not self._events:
            self._drain_and_convert()
        if self._events:
            return self._events.popleft()
        return None

    def _enqueue_raw(self, evt_type: int, stream_id: int, data,
                     is_fin: bool, error_code: int,
                     stream_ctx_ptr: int) -> None:
        """Engine-side: append a raw event tuple as a QuicEvent.

        Routes one drained SPSC entry into this connection's queue.
        Mirrors the conversion logic in _drain_and_convert. Called by
        QuicEngine after demuxing by cnx_ptr.
        """
        if evt_type == _EVT_STREAM_DATA:
            self._adopt_stream_ctx(stream_id, stream_ctx_ptr)
            self._events.append(StreamDataReceived(
                stream_id=stream_id,
                data=data if data is not None else memoryview(b""),
                end_stream=False,
            ))
        elif evt_type == _EVT_STREAM_FIN:
            self._adopt_stream_ctx(stream_id, stream_ctx_ptr)
            self._events.append(StreamDataReceived(
                stream_id=stream_id,
                data=data if data is not None else memoryview(b""),
                end_stream=True,
            ))
        elif evt_type == _EVT_STREAM_RESET:
            self._adopt_stream_ctx(stream_id, stream_ctx_ptr)
            self._events.append(StreamReset(
                stream_id=stream_id, error_code=error_code,
            ))
        elif evt_type == _EVT_STOP_SENDING:
            self._adopt_stream_ctx(stream_id, stream_ctx_ptr)
            stream_ctx_mark_gone(stream_ctx_ptr)
            self._drop_stream_tx(stream_id)
            self._events.append(StopSendingReceived(
                stream_id=stream_id, error_code=error_code,
            ))
        elif evt_type in (_EVT_CLOSE, _EVT_APP_CLOSE):
            self._closed = True
            self._append_terminated(evt_type, error_code, data, is_fin)
            # Wake parked drain waiters — see matching block ~line 256.
            for ev in self._stream_tx_drain_events.values():
                ev.set()
            ring_ev = getattr(self._transport, '_tx_event_ring_drain_event', None)
            if ring_ev is not None:
                ring_ev.set()
            self._destroy_stream_ctxs()
            # Companion of the client-path close block: last datagram
            # ring release + wake parked datagram writers.
            self._dgram_tx_drain_event.set()
            self._release_dgram_ring()
            # See companion block: zero cnx ptr so observer accessors
            # short-circuit cleanly rather than UAF on the freed cnx.
            self._cnx_ptr = 0
        elif evt_type == _EVT_READY:
            alpn = self._negotiated_alpn(0)
            self._events.append(HandshakeCompleted(
                alpn_protocol=alpn, session_resumed=self._session_resumed(0)))
            self._events.append(ProtocolNegotiated(alpn_protocol=alpn))
        elif evt_type == _EVT_DATAGRAM:
            self._events.append(DatagramFrameReceived(
                data=data if data is not None else memoryview(b""),
            ))
        elif evt_type == _EVT_STREAM_TX_DRAINED:
            # Engine-side mirror of _handle_raw_event's STREAM_TX_DRAINED
            # case. Picoquic worker drained sc->tx after Python had armed
            # tx_drain_pending; wake the blocked writer on this stream.
            # Without this branch the engine-routed dispatch silently
            # dropped the wake and producers parked in stream_write_drain
            # forever.
            event = self._stream_tx_drain_events.get(stream_id)
            if event is not None:
                event.set()
        elif evt_type == _EVT_DATAGRAM_TX_DRAINED:
            # Worker popped a record from a ring that had a blocked
            # writer (edge-triggered via db->drain_pending).
            self._dgram_tx_drain_event.set()
            if self._dgram_mark_owed and self._dgram_ring and self._cnx_ptr:
                if self._transport.dgram_mark_ready(
                        self._cnx_ptr, self._dgram_ring) == 0:
                    self._dgram_mark_owed = False
        elif evt_type == _EVT_DATAGRAM_ACKED:
            self._datagrams_acked += 1
        elif evt_type == _EVT_DATAGRAM_LOST:
            self._datagrams_lost += 1
        elif evt_type == _EVT_PATH_MTU_CHANGED:
            self._events.append(_path_mtu_changed(stream_id, error_code))
        elif evt_type == _EVT_STREAM_DESTROY:
            stream_ctx_mark_gone(stream_ctx_ptr)
            self._sc_owned.discard(stream_ctx_ptr)
            self._drop_stream_tx(stream_id)
            self._tx_gone.pop(stream_id, None)

    def _get_or_create_stream_ctx(self, stream_id: int) -> int:
        """Lazy-allocate the per-stream wrapper. Both TX and RX paths
        funnel through here so a single wrapper covers bidi streams."""
        # Post-close: do not lazy-allocate. _destroy_stream_ctxs ran in
        # the close handler and any fresh sc inserted here has no
        # cleanup path (the close handler won't fire again). Returning
        # 0 signals the caller to short-circuit cleanly.
        if self._closed:
            return 0
        sc = self._stream_ctxs.get(stream_id)
        if sc is None:
            if stream_id in self._tx_gone:
                raise ConnectionError(f"stream {stream_id} is gone")
            sc = stream_ctx_create()
            self._stream_ctxs[stream_id] = sc
            self._sc_owned.add(sc)
        return sc

    def _adopt_stream_ctx(self, stream_id: int, sc: int) -> None:
        if sc and not self._stream_ctxs_dropped:
            self._sc_owned.add(sc)
            if (stream_id not in self._stream_ctxs
                    and stream_id not in self._tx_gone):
                self._stream_ctxs[stream_id] = sc

    def _destroy_stream_ctxs(self) -> None:
        """Drop the connection's reference to every stream context, on
        close or stop(). A context is freed when the last reference goes;
        queued events and live StreamChunks hold their own. Idempotent."""
        self._stream_ctxs_dropped = True
        self._stream_ctxs.clear()
        self._tx_open.clear()
        self._tx_fin.clear()
        self._tx_gone.clear()
        for sc in self._sc_owned:
            stream_ctx_mark_gone(sc)
            stream_ctx_destroy(sc)
        self._sc_owned.clear()

    def send_stream_data(self, stream_id: int, data: bytes,
                         end_stream: bool = False,
                         priority: int | None = None,
                         chain: int | None = None,
                         order: int | None = None) -> None:
        """Send data on a stream — PULL-model with real backpressure.

        Calls the atomic Cython send primitive that bundles per-stream-
        ring push + MARK_ACTIVE event push + worker wake-up under a
        single GIL hold. All-or-nothing: on BufferError, no bytes are
        committed to sc->tx, so the caller can retry the SAME data
        buffer without risking duplicated bytes on the wire.

        Raises BufferError on any retryable backpressure (TX event ring
        full or per-stream send ring full); raises MemoryError on
        allocation failure. `priority` is set_stream_priority() and
        `chain` (with `order`, default 0) set_stream_chain() ahead of
        these bytes, in one event on a stream's first write.

        Raises ConnectionError on a stream reset here or stopped by the
        peer, until picoquic retires it.

        Post-close: returns cleanly without committing or raising.
        Mirrors the WT-side self-protective gate so producers racing
        teardown do not orphan a fresh sc per call.
        """
        if self._closed:
            return
        sc = self._get_or_create_stream_ctx(stream_id)
        if sc == 0:
            return
        rc = self._transport.tx_send_atomic(
            stream_id,
            data if data is not None else b"",
            end_stream,
            self._cnx_ptr,
            sc,
            getattr(self._configuration, 'stream_ring_cap',
                    _STREAM_RING_CAP),
            -1 if priority is None else priority,
            chain,
            order,
        )
        if rc == 1:
            raise BufferError(
                f"TX event ring full (stream={stream_id})"
            )
        if rc == 2:
            raise StreamRingFull(
                f"per-stream send ring full "
                f"(stream={stream_id}, need={len(data) if data else 0})"
            )
        if rc < 0:
            raise MemoryError(
                f"send_stream_data alloc failed (stream={stream_id})"
            )
        if end_stream:
            self._tx_open.pop(stream_id, None)
            self._tx_fin[stream_id] = sc
        else:
            self._tx_open[stream_id] = sc

    async def send_stream_data_drained(self, stream_id: int, data: bytes,
                                         end_stream: bool = False,
                                         *,
                                         soft_yield_at: float = 0.5,
                                         hard_wait_at: float = 0.9,
                                         priority: int | None = None,
                                         chain: int | None = None,
                                         order: int | None = None) -> None:
        """Send with built-in TX-ring backpressure for raw QUIC.

        Composes send_stream_data + get_tx_data_drain_event + tx_event_ring_fill
        and the connection-global tx_event_ring_drain_event so every caller
        gets worker-thread-aware pacing without copying the heuristic.
        Mirrors aiopquic.asyncio.WebTransportSession.send_stream_data_drained.

        Layers:
          - hard ring-saturation guard: await the connection-global
            tx_event_ring_drain_event when tx_event_ring_fill > hard_wait_at
            (default 0.9). Uses the clear-arm-recheck-wait pattern so
            there is no lost wakeup if the worker drains the ring
            between our threshold check and the wait.
          - send: atomic push to sc->tx + MARK_ACTIVE under one GIL hold.
          - soft post-send yield: await asyncio.sleep(0) when
            tx_event_ring_fill > soft_yield_at (default 0.5).
          - BufferError retry: await the one drain event the failed
            send armed: the stream's event on StreamRingFull, the
            connection-global ring event otherwise. On StreamRingFull
            the worker wakes the stream once len(data) bytes are free
            (set_tx_data_drain_need), not on its next pull. After a
            stream wake that freed less, re-arm and wait again without
            retrying the send.

        Application-level policies (byte budgets, fairness) belong
        above this layer. The canonical per-stream byte-budget
        primitive trio is:
          - tx_data_ring_used(stream_id) — data-ring queue depth
            (where the payload actually lives in pull mode)
          - set_tx_data_drain_pending(stream_id) — request a wake
            on next sc->tx drain below sc->tx-full
          - get_tx_data_drain_event(stream_id) — the per-stream wake
        Pair these in a clear-arm-recheck-wait loop above the call
        to this helper.
        """
        # Connection TX gate at the stream-creation boundary: raw QUIC
        # creates the per-stream sc lazily on first write, so "sid not
        # yet in _stream_ctxs" IS stream creation. Park while this
        # connection's queued TX exceeds QuicConfiguration.
        # tx_max_queued_bytes; resume below cap/2. The process-wide
        # total, one load, gates the per-stream sum. The green-light is
        # connection drain capacity — any stream's drain frees budget —
        # so one wedged stream can never stall the gate. Bounds producer
        # run-ahead that per-stream caps miss under short-stream churn
        # (fresh stream = fresh budget).
        if stream_id not in self._stream_ctxs:
            if stream_id in self._tx_gone:
                raise ConnectionError(f"stream {stream_id} is gone")
            cap = getattr(self._configuration, 'tx_max_queued_bytes',
                          4 * 1024 * 1024)
            if (cap and tx_data_bytes_queued() > cap
                    and self._tx_backlog() > cap):
                low = cap // 2
                while not self._closed and self._tx_backlog() > low:
                    await asyncio.sleep(0.002)
            if self._closed:
                # Yield before the no-op return: an await that never
                # suspends starves the event loop — a produce loop
                # calling this on a closed cnx would otherwise spin
                # at 100% with cancellation undeliverable.
                await asyncio.sleep(0)
                return
            # Cooperative yield at the stream-creation boundary — the
            # raw-QUIC mirror of WT create_stream's worker round-trip
            # suspension. The raw send path otherwise never truly
            # suspends under an unpaced producer, so this process's
            # OWN eventfd drain starves: housekeeping events
            # (STREAM_DESTROY/released) drop off the full ring and
            # scs leak — measured 110K alive / 94K dropped destroy
            # events on a 2-process publisher. One loop turn per
            # stream (~600/s at full churn) services the drain and
            # any co-located consumer.
            await asyncio.sleep(0)
        # Created only on a full stream ring: STREAM_TX_DRAINED is routed
        # on the loop, so none can arrive between BufferError and creation.
        sc_event = self._stream_tx_drain_events.get(stream_id)
        ring_event = self._transport.tx_event_ring_drain_event
        need = len(data) if data else 0
        refill = False
        while True:
            # Close-time guard: _EVT_CLOSE / _EVT_APP_CLOSE handlers
            # set every per-stream event and the ring event explicitly
            # to unpark waiters. Without this check the producer would
            # observe set() events, fall through, call send_stream_data
            # on a closed cnx, and propagate that failure into the
            # caller. Return cleanly instead. STREAM_DESTROY also sets
            # the per-stream event before popping it (see handler).
            # The sleep(0) guarantees this coroutine suspends at least
            # once even on a dead cnx — without it an unpaced produce
            # loop never yields, the event loop never runs again, and
            # task cancellation can never be delivered (100% spin).
            if self._closed:
                await asyncio.sleep(0)
                return
            # A reset, STOP_SENDING or STREAM_DESTROY took the stream's
            # Event while we waited; a retry would allocate a fresh sc for
            # a stream picoquic no longer has.
            if (sc_event is not None
                    and self._stream_tx_drain_events.get(stream_id) is not sc_event):
                raise ConnectionError(f"stream {stream_id} is gone")
            # A stream wake that freed less than the write needs: re-arm
            # (clear-arm-recheck) and wait again instead of a failing send.
            if refill:
                refill = False
                sc = self._stream_ctxs.get(stream_id, 0)
                tx = stream_ctx_get_tx(sc) if sc else 0
                if tx and stream_buf_free(tx) < need:
                    sc_event.clear()
                    self._transport.set_tx_data_drain_need(sc, need)
                    if stream_buf_free(tx) < need:
                        await sc_event.wait()
                        if self._closed:
                            return
                        refill = True
                        continue
            # Connection-global ring pressure: tx_event_ring_fill reads the
            # SPSC TX event ring. Wait on the connection-global ring
            # event, NOT the per-stream sc->tx event (which is only
            # armed when sc->tx fills).
            if self.tx_event_ring_fill() > hard_wait_at:
                ring_event.clear()
                if (not self._transport.arm_tx_event_ring_drain_pending()
                        or self.tx_event_ring_fill() <= hard_wait_at):
                    continue
                await ring_event.wait()
                continue
            # Clear both events BEFORE the send. If the worker fires
            # them during our send_stream_data call (race between the
            # Cython arming and us catching the exception), the set
            # will land AFTER our clear and be captured on the wait.
            # Clearing AFTER the BufferError loses that wakeup.
            if sc_event is not None:
                sc_event.clear()
            ring_event.clear()
            try:
                self.send_stream_data(stream_id, data, end_stream=end_stream,
                                      priority=priority, chain=chain,
                                      order=order)
                if self.tx_event_ring_fill() > soft_yield_at:
                    await asyncio.sleep(0)
                return
            except StreamRingFull:
                # The send armed only sc->tx_drain_pending; ask the worker
                # to wake us once the write fits, not on its next pull. A
                # pull before this took the send's own arm and wakes us.
                if sc_event is None:
                    sc_event = self.get_tx_data_drain_event(stream_id)
                self._transport.set_tx_data_drain_need(
                    self._stream_ctxs.get(stream_id, 0), need, own_full=True)
                wake = sc_event
            except BufferError:
                # The send armed only tx_event_ring_drain_pending.
                wake = ring_event
            await wake.wait()
            # Re-check close after the wait — the close handler
            # may have set our events to unpark us cleanly.
            if self._closed:
                return
            refill = wake is sc_event

    def send_datagram_frame(self, data: bytes) -> int:
        """Queue one datagram for the pull-model send path.

        Returns the number of payload bytes accepted: len(data) on
        success, 0 when the per-connection record ring is full —
        backpressure; wait on get_datagram_tx_drain_event() and retry
        the SAME payload (records are all-or-nothing, nothing was
        committed).

        Raises:
            ValueError: payload is empty or exceeds
                datagram_max_payload. The send ring cannot carry an
                empty record, and a QUIC DATAGRAM frame cannot be
                fragmented — permanent, do not retry.
            ConnectionError: connection not ready or already closed.
        """
        if self._closed or self._cnx_ptr == 0:
            raise ConnectionError(
                "send_datagram_frame: connection not ready or closed")
        if not data:
            raise ValueError("send_datagram_frame: empty payload")
        self._ensure_dgram_ring()
        if self._dgram_mark_owed:
            if self._transport.dgram_mark_ready(
                    self._cnx_ptr, self._dgram_ring) == 0:
                self._dgram_mark_owed = False
        if not isinstance(data, bytes):
            data = bytes(data)
        rc = self._transport.dgram_send(
            self._cnx_ptr, self._dgram_ring, data)
        if rc == -1:
            raise ValueError(
                f"datagram payload {len(data)} exceeds "
                f"datagram_max_payload="
                f"{self._configuration.datagram_max_payload} "
                f"(DATAGRAM frames cannot be fragmented)")
        if rc == 0:
            self._dgram_tx_drain_event.clear()
            return 0
        if rc == 2:
            # Record committed but the mark didn't post (TX event ring
            # full). Re-posted at the next send or ring drain.
            self._dgram_mark_owed = True
            self._transport._owe_dgram_mark(self)
        return len(data)

    def _repost_dgram_mark(self) -> None:
        if not (self._dgram_mark_owed and self._dgram_ring and self._cnx_ptr):
            return
        if self._transport.dgram_mark_ready(self._cnx_ptr, self._dgram_ring) == 0:
            self._dgram_mark_owed = False
        else:
            self._transport._owe_dgram_mark(self)

    def get_datagram_tx_drain_event(self) -> asyncio.Event:
        """Event set when the worker drains room in the datagram record
        ring after a full send_datagram_frame (return 0), and on close
        so waiters never park forever."""
        return self._dgram_tx_drain_event

    def datagram_ring_stats(self):
        """Producer/consumer counters for this connection's datagram
        TX record ring (None before the first datagram send)."""
        if self._dgram_ring == 0:
            return None
        return self._transport.dgram_ring_stats(self._dgram_ring)

    @property
    def datagrams_acked(self) -> int:
        return self._datagrams_acked

    @property
    def datagrams_lost(self) -> int:
        return self._datagrams_lost

    def max_datagram_payload(self) -> int:
        """Guaranteed per-datagram payload ceiling right now:
        min(local TP, peer TP, 1200 — the size picoquic admits without
        consulting live path MTU). 0 = peer did not negotiate datagrams
        or handshake not complete; doubles as the capability check."""
        if self._cnx_ptr == 0:
            return 0
        cap = self._transport.datagram_payload_ceiling(self._cnx_ptr)
        # Keep the H3Connection-compat attribute honest now that the
        # peer's TP is actually consulted.
        if cap:
            self._remote_max_datagram_frame_size = cap
        return cap

    def _ensure_dgram_ring(self) -> int:
        if self._dgram_ring == 0:
            cfg = self._configuration
            self._dgram_ring = self._transport.dgram_ring_create(
                cfg.datagram_ring_bytes, cfg.datagram_max_payload)
        return self._dgram_ring

    @property
    def transport(self) -> TransportContext:
        """The TransportContext (shard) this connection runs on; a DestSet
        holding its destinations is bound to it."""
        return self._transport

    def _fanout_dest(self, stream_id: int):
        """This stream as a DestSet.add() entry. None when the connection
        is closed or the stream has not been written to yet."""
        if self._closed or self._cnx_ptr == 0:
            return None
        sc = self._stream_ctxs.get(stream_id)
        if not sc:
            return None
        return (self._transport, FANOUT_QUIC_STREAM, self._cnx_ptr,
                stream_id, sc,
                getattr(self._configuration, 'stream_ring_cap',
                        _STREAM_RING_CAP),
                None)

    def _fanout_open_dest(self, size: int):
        """A new local uni stream for TransportContext.fanout_open():
        (cnx_ptr, stream_id, sc, ring_cap), or FANOUT_GONE when closed,
        FANOUT_TOO_LARGE when size is over the stream ring."""
        if self._closed or self._cnx_ptr == 0:
            return FANOUT_GONE
        cap = getattr(self._configuration, 'stream_ring_cap',
                      _STREAM_RING_CAP)
        if size > cap:
            return FANOUT_TOO_LARGE
        sid = self.get_next_available_stream_id(is_unidirectional=True)
        sc = self._get_or_create_stream_ctx(sid)
        if sc:
            self._tx_open[sid] = sc
        return (self._cnx_ptr, sid, sc, cap)

    def _fanout_open_undo(self, stream_id: int) -> None:
        """Take back a _fanout_open_dest() stream that took no bytes."""
        sc = self._stream_ctxs.pop(stream_id, None)
        self._tx_open.pop(stream_id, None)
        if sc:
            self._sc_owned.discard(sc)
            stream_ctx_destroy(sc)
        if self._next_uni_id == stream_id + 4:
            self._next_uni_id = stream_id

    def _fanout_datagram_dest(self):
        """This connection as a DestSet.add_datagram() entry. None when not
        ready or closed."""
        if self._closed or self._cnx_ptr == 0:
            return None
        return (self._transport, FANOUT_QUIC_DATAGRAM, self._cnx_ptr, 0,
                self._ensure_dgram_ring(), 0, None)

    def _release_dgram_ring(self) -> None:
        if self._dgram_ring:
            dgram_ring_mark_closed(self._dgram_ring)
            self._transport.dgram_ring_release(self._dgram_ring,
                                               self._cnx_ptr)
            self._dgram_ring = 0

    def get_stream_buf_stats(self, stream_id: int):
        """Return (pushed, popped, push_hash, pop_hash) for the per-stream
        TX byte ring. pushed and popped are cumulative byte totals; in a
        clean run they are equal at stream close. push_hash and pop_hash
        are FNV-1a accumulators (only meaningful when AIOPQUIC_TX_HASH=1
        was set when the ring was created); equal hashes prove byte-for-
        byte conservation through the ring. Returns None if the stream
        has no per-stream wrapper or no TX ring on that wrapper.
        """
        sc = self._stream_ctxs.get(stream_id)
        if sc is None:
            return None
        sb = stream_ctx_get_tx(sc)
        if not sb:
            return None
        return stream_buf_stats(sb)

    def get_next_available_stream_id(self, is_unidirectional: bool = False) -> int:
        """Allocate the next stream ID."""
        if is_unidirectional:
            stream_id = self._next_uni_id
            self._next_uni_id += 4
        else:
            stream_id = self._next_bidi_id
            self._next_bidi_id += 4
        return stream_id

    def reset_stream(self, stream_id: int, error_code: int,
                     reliable_size: int = 0) -> None:
        """Reset a stream with the given error code.

        With reliable_size and reset_stream_at negotiated, the reset is a
        RESET_STREAM_AT: the first reliable_size bytes written (capped at
        what was written) still reach the peer. Sends stop at them, and
        the reset waits until they are sent. Otherwise RESET_STREAM, which
        may lose bytes not yet delivered. On a stream we only receive on,
        the request is dropped and counted in tx_wrong_direction_dropped.
        Unsent bytes stop counting against the TX budget, and later or
        parked writes on the stream raise ConnectionError.

        Raises:
            ValueError: reliable_size outside 0..2**32-1.
        """
        if not 0 <= reliable_size <= 0xFFFFFFFF:
            raise ValueError("reset_stream: reliable_size out of range")
        sc = (self._stream_ctxs.get(stream_id)
              or self._tx_gone.get(stream_id, 0))
        stream_ctx_mark_gone(sc)
        self._transport.push_tx_event(
            _TX_STREAM_RESET, stream_id,
            error_code=error_code, cnx_ptr=self._cnx_ptr,
            stream_ctx=sc,
            aux=reliable_size,
        )
        self._drop_stream_tx(stream_id)
        self._transport.wake_up()

    def reset_stream_at_negotiated(self) -> bool:
        """Both ends advertised RESET_STREAM_AT, so reset_stream keeps its
        reliable_size. False until the handshake completes."""
        if self._cnx_ptr == 0:
            return False
        return self._transport.reset_stream_at_negotiated(self._cnx_ptr)

    def stream_released(self, stream_id: int) -> bool:
        """True once nothing is left to reset on a stream this endpoint
        opened: picoquic has released it (all data and FIN acknowledged,
        or its reset acknowledged; a bidi stream also needs the peer's
        direction ended), or the connection is closed.

        Ask only about streams written to, e.g. after FIN: a stream is
        not tracked until its first write, so asking earlier reads True."""
        return self._closed or (stream_id not in self._stream_ctxs
                                and stream_id not in self._tx_gone)

    def stop_stream(self, stream_id: int, error_code: int) -> None:
        """Send STOP_SENDING on a stream. On a stream we only send on, the
        request is dropped and counted in tx_wrong_direction_dropped."""
        self._transport.push_tx_event(
            _TX_STOP_SENDING, stream_id,
            error_code=error_code, cnx_ptr=self._cnx_ptr,
            stream_ctx=(self._stream_ctxs.get(stream_id)
                        or self._tx_gone.get(stream_id, 0)),
        )
        self._transport.wake_up()

    def set_stream_priority(self, stream_id: int, priority: int) -> int:
        """Relative send priority for one stream (RFC 9000 §2.3).

        0 is highest, 255 lowest; picoquic's default is 9. Applies to an
        already-open stream, and picoquic creates the stream if it has
        not seen the id yet, so a subscription may re-prioritise
        mid-track and the change lands on whatever is not yet scheduled.

        The LSB selects the scheduling discipline among streams of EQUAL
        priority, it is not a priority bit: even orders by
        least-recently-sent (round robin), odd orders by lowest stream id
        (FIFO), and only an even band is reordered after a send — an odd
        band never rotates. Adjacent values therefore behave
        qualitatively differently. No policy is applied here; the caller
        owns that choice and should clear the LSB to get round robin.

        Returns 0 when the event was posted, 1 when the TX event ring is
        full — in which case the priority is NOT applied and the stream
        keeps its current one; wait on tx_event_ring_drain_event and
        retry. Posting only queues the call: picoquic can still refuse it
        with an invalid stream id (wrong parity for this endpoint), an
        already-closed stream, or an allocation failure. Those outcomes
        are visible in the transport's set_priority_rejected and
        set_priority_last_err counters, not in this return value.

        Raises:
            ConnectionError: no transport, or the cnx is not open.
        """
        if self._cnx_ptr == 0 or self._transport is None:
            raise ConnectionError("set_stream_priority: cnx not open")
        return self._transport.set_stream_priority(
            self._cnx_ptr, stream_id, priority)

    def set_stream_chain(self, stream_id: int, chain: int, order: int) -> int:
        """Send a stream as part of `chain`, at rank `order` in it.

        A chain is its id on this connection. Its streams are sent one at
        a time, by increasing (order, stream id): the first one with data
        to send is scheduled, the others wait; one beyond the peer's
        stream limit waits while another can send. The chain competes
        with the other streams of its priority level as one stream: round
        robin at an even level, where it keeps its turn when it moves to
        its next stream, lowest stream id at an odd level. Give a chain's
        streams one priority: the scheduled stream competes at its own.
        Typical use, at an even level: one chain per track, the group
        number as order, so groups go in order and tracks share the
        bandwidth. Chain 0 takes the stream out of its chain.

        Returns 0 when the event was posted, 1 when the TX event ring is
        full (nothing applied; wait on tx_event_ring_drain_event and
        retry). Refusals, such as a stream that has sent its FIN or is
        resetting, are counted in the transport's set_chain_rejected and
        set_chain_last_err counters.

        Raises:
            ConnectionError: no transport, or the cnx is not open.
        """
        if self._cnx_ptr == 0 or self._transport is None:
            raise ConnectionError("set_stream_chain: cnx not open")
        sc = self._get_or_create_stream_ctx(stream_id)
        if sc == 0:
            raise ConnectionError("set_stream_chain: cnx not open")
        return self._transport.set_stream_chain(
            self._cnx_ptr, stream_id, chain, order, sc)

    def set_default_stream_priority(self, priority: int) -> None:
        """Priority that newly created streams start at.

        Reached through a connection but **not scoped to one**: it writes
        the QUIC context's default, shared by every connection on this
        TransportContext, and applies only to streams created after the
        call. Same LSB semantics as set_stream_priority().
        """
        self._transport.set_default_stream_priority(priority)

    def set_datagram_priority(self, priority: int) -> int:
        """Send priority of this connection's datagrams against its streams.

        Same scale as stream priority: 0 highest, 255 lowest, picoquic's
        default 9. Streams of a higher priority go before datagrams;
        streams of a lower one only when no datagram is waiting; at equal
        priority datagrams and those streams take turns.

        Returns 0 when posted, 1 when the TX event ring is full (nothing
        applied; wait on tx_event_ring_drain_event and retry).

        Raises:
            ConnectionError: no transport, or the cnx is not open.
        """
        if self._cnx_ptr == 0 or self._transport is None:
            raise ConnectionError("set_datagram_priority: cnx not open")
        return self._transport.set_datagram_priority(self._cnx_ptr, priority)

    def set_congestion_control_algorithm(self, name: str,
                                         options: str | None = None) -> int:
        """Switch this connection's congestion control to `name` (experimental).

        Connection-wide: every path switches. RTT and bandwidth estimates
        carry over; the new algorithm starts seeded with each path's
        previous window and checks it with its own resume logic.

        Returns 0 when posted, 1 when the TX event ring is full (nothing
        applied; wait on tx_event_ring_drain_event and retry).

        Raises:
            ValueError: unknown algorithm name or bad options.
            ConnectionError: no transport, or the cnx is not open.
        """
        if self._cnx_ptr == 0 or self._transport is None:
            raise ConnectionError("set_congestion_control_algorithm: cnx not open")
        return self._transport.set_congestion_control_algorithm(
            self._cnx_ptr, name, options)

    def set_default_datagram_priority(self, priority: int) -> None:
        """Datagram priority that new connections start at.

        Writes the QUIC context's default, shared by every connection on
        this TransportContext, and applies only to connections created
        after the call; set_datagram_priority() changes this one.
        """
        self._transport.set_default_datagram_priority(priority)

    def close(self, error_code: int = 0, frame_type: int | None = None,
              reason_phrase: str = "") -> None:
        """APPLICATION_CLOSE with error_code and reason_phrase (512 bytes max).
        frame_type is unused."""
        if self._transport is not None and not self._closed:
            reason = (reason_phrase.replace("\0", "").encode("utf-8")[:512]
                      .decode("utf-8", "ignore").encode("utf-8"))
            self._transport.push_tx_event(
                _TX_CLOSE, 0, data=reason or None,
                error_code=error_code, cnx_ptr=self._cnx_ptr,
            )
            self._transport.wake_up()
            self._closed = True
        # NOTE: per-stream send rings are intentionally NOT destroyed
        # here. picoquic-pthread may still hold stream_ctx pointers to
        # them; freeing now risks use-after-free. Proper lifecycle
        # requires an explicit deactivate→free dance via picoquic
        # mark_active_stream(active=0) before destroy. Until that lands,
        # buffers are reclaimed at process exit. Acceptable for tests
        # and short-lived sessions; leaks per long-lived connection
        # otherwise — TODO before production ship.

    def stop(self) -> None:
        """Stop the transport entirely.

        For engine-spawned connections this is a no-op; the engine
        owns the transport and shuts it down on engine.close().
        """
        if self._engine is not None:
            return
        if self._transport is not None:
            _release_reader(self._transport)
            self._transport.stop()
            self._transport = None
        # The worker is joined: a close event it never delivered (aclose()
        # timed out) cannot free these any more.
        self._closed = True
        self._destroy_stream_ctxs()


def _release_reader(transport) -> None:
    """Remove transport's loop reader before stop() closes its wake fd."""
    # Imported here: aiopquic.asyncio imports this module.
    from aiopquic.asyncio._rxwatch import release
    release(transport)


class QuicEngine:
    """Server-side multiplexer over a single picoquic engine.

    Owns the TransportContext, drains SPSC events, and routes them by
    cnx pointer to a per-connection QuicConnection. On the first READY
    event for a new cnx, calls create_protocol(connection) to spawn a
    fresh user protocol bound to that connection.

    The engine is what serve() returns to the user. Lifetime of all
    connections is bound to the engine (engine.close() tears them
    down). Used only for the server case; client connect() wraps a
    standalone QuicConnection.
    """

    def __init__(self, *, configuration: QuicConfiguration,
                 create_protocol, stream_handler=None):
        # QuicClientEngine passes None and sets its own, a client's, later.
        self._server = configuration is not None
        self._configuration = (configuration if configuration is None
                               else _server_configuration(configuration))
        self._create_protocol = create_protocol
        self._stream_handler = stream_handler
        self._transport: TransportContext | None = None
        self._connections: dict[int, QuicConnection] = {}
        self._protocols: dict[int, "object"] = {}

    def _start_transport(self, port: int = 0, **extra) -> None:
        """extra kwargs pass straight through to TransportContext.start,
        overriding the configuration-derived defaults (single-port
        dual-stack serving threads wt_path/dual/alpn_list this way)."""
        if self._transport is not None:
            return
        cfg = self._configuration
        if cfg.event_ring_capacity is not None:
            self._transport = TransportContext(
                ring_capacity=cfg.event_ring_capacity)
        else:
            self._transport = TransportContext()
        keylog = cfg.secrets_log_file or os.environ.get('SSLKEYLOGFILE')
        # Single configured ALPN keeps the simple default_alpn path
        # (byte-identical to before). Multiple ALPNs switch to the
        # negotiation path: client offers the list (request_alpn_list),
        # server selects (alpn_select_fn) — both require default_alpn
        # NULL, which start() sets when alpn_list is given.
        kwargs = dict(
            port=port,
            cert_file=cfg.certificate_file,
            key_file=cfg.private_key_file,
            alpn=(cfg.alpn_protocols[0]
                  if cfg.alpn_protocols and len(cfg.alpn_protocols) == 1
                  else None),
            alpn_list=(list(cfg.alpn_protocols)
                       if cfg.alpn_protocols and len(cfg.alpn_protocols) > 1
                       else None),
            is_client=False if self._server else cfg.is_client,
            verify_peer=_verifies_server(cfg),
            ca_file=getattr(cfg, 'cafile', None),
            client_auth=_client_auth(cfg, self._server),
            key_exchange_groups=getattr(cfg, 'key_exchange_groups', None),
            idle_timeout_ms=int(cfg.idle_timeout * 1000),
            max_datagram_frame_size=(cfg.max_datagram_frame_size or 0),
            keylog_filename=keylog,
            rx_data_ring_cap=cfg.max_stream_data,
            congestion_control_algorithm=cfg.congestion_control_algorithm,
            congestion_control_options=cfg.congestion_control_options,
            packet_train_mode=cfg.packet_train_mode,
            initial_max_data=cfg.max_data,
            initial_max_streams_uni=getattr(cfg, 'max_streams_uni', 0) or 0,
            initial_max_streams_bidi=getattr(cfg, 'max_streams_bidi', 0) or 0,
            keep_alive_interval_ms=int((cfg.keep_alive_interval or 0)
                                        * 1000),
            socket_buffer_size=(cfg.socket_buffer_size or 0),
            qlog_dir=cfg.qlog_dir,
            max_connections=getattr(cfg, 'max_connections', 256),
            cipher_suite=cfg.cipher_suite or 0,
            key_update_interval=cfg.key_update_interval or 0,
            ticket_file=cfg.session_ticket_file if cfg.is_client else None,
            ip_family=-1 if cfg.ip_family is None else cfg.ip_family,
            pmtud_policy=cfg.pmtud,
            mtu_max=getattr(cfg, 'mtu_max', None) or 0,
            path_refresh_interval=getattr(cfg, 'path_refresh_interval', None) or 0.0,
            reset_stream_at=getattr(cfg, 'reset_stream_at', True),
        )
        kwargs.update(extra)
        self._transport.start(**kwargs)

    @property
    def eventfd(self) -> int:
        if self._transport is None:
            return -1
        return self._transport.eventfd

    def drain_and_route(self) -> None:
        """Drain SPSC events and route to per-cnx protocols.

        For each event:
          - cnx_ptr == 0: engine-level (transport ready); ignored here.
          - cnx_ptr unknown: first READY for a new cnx — spawn
            QuicConnection + protocol via create_protocol().
          - cnx_ptr known: enqueue raw event on that connection, then
            drive the bound protocol to drain it.
        """
        if self._transport is None:
            return
        drain_and_route(self._transport, self.route_event)

    def route_event(self, ev) -> None:
        """Route one already-drained event (also the entry point for an
        external router that owns the eventfd reader, e.g. single-port
        dual-stack dispatch)."""
        (evt_type, stream_id, data, is_fin, error_code,
         cnx_ptr, stream_ctx_ptr, _sc_ptr) = ev
        if cnx_ptr == 0:
            return  # engine-level event, not per-cnx
        conn = self._connections.get(cnx_ptr)
        if conn is None:
            if evt_type in (_EVT_CLOSE, _EVT_APP_CLOSE, _EVT_PATH_MTU_CHANGED):
                # picoquic reports a peer's close as application_close,
                # then close: the connection left on the first. A size
                # change never creates a connection.
                return
            conn = QuicConnection(
                configuration=self._configuration,
                engine=self, cnx_ptr=cnx_ptr,
            )
            self._connections[cnx_ptr] = conn
            proto = self._create_protocol(
                conn, stream_handler=self._stream_handler,
            )
            # Engine owns the eventfd reader; bind protocol to the
            # loop without adding a second reader (which would
            # replace ours and break demux for all other cnx).
            import asyncio as _asyncio
            proto._loop = _asyncio.get_event_loop()
            self._protocols[cnx_ptr] = proto
        conn._enqueue_raw(evt_type, stream_id, data, is_fin,
                          error_code, stream_ctx_ptr)
        proto = self._protocols[cnx_ptr]
        proto._process_events()
        if evt_type in (_EVT_CLOSE, _EVT_APP_CLOSE):
            self._connections.pop(cnx_ptr, None)
            self._protocols.pop(cnx_ptr, None)

    def close(self) -> None:
        """Tear down all connections and stop the transport.

        Order matters: stop the transport (joins the picoquic worker
        thread, then runs picoquic_free which fires picoquic_callback_close
        on the per-cnx callback for every cnx) BEFORE clearing
        self._connections / self._protocols. picoquic_free's close
        callbacks push _EVT_CLOSE events to the SPSC RX ring; those
        events carry per-stream wrapper (aiopquic_stream_ctx_t*)
        pointers picoquic still holds via app_stream_ctx. If we cleared
        Python state first, GC could destroy QuicConnection objects
        whose _stream_ctxs dicts hold the same wrapper pointers, and
        picoquic_free would then walk freed memory.

        Pre-2026-05-05 ordering (clear-then-stop) reproduced an
        intermittent SEGV in transport.stop on aiomoqt full pytest
        ~10% of runs.
        """
        # Push CLOSE events for any still-open cnxs; the worker will
        # drain these as it goes through teardown inside transport.stop.
        for proto in list(self._protocols.values()):
            try:
                proto.close()
            except Exception:
                pass
        # Stop transport first — joins worker, runs picoquic_free,
        # fires every close callback while Python wrappers are alive.
        if self._transport is not None:
            _release_reader(self._transport)
            self._transport.stop()
            self._transport = None
        # CLOSE events still queued are never routed: end each connection
        # here, so its protocol sees ConnectionTerminated.
        for cnx_ptr, conn in list(self._connections.items()):
            conn._engine_closed()
            proto = self._protocols.get(cnx_ptr)
            if proto is not None:
                proto._process_events()
        # Now safe to drop Python state; picoquic is fully torn down.
        self._connections.clear()
        self._protocols.clear()
