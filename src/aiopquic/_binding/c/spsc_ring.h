/*
 * spsc_ring.h — Lock-free Single Producer Single Consumer ring buffer.
 *
 * Uses C11 atomics with acquire/release ordering.
 * Cache-line aligned head/tail to avoid false sharing.
 *
 * Each entry carries an owned data buffer (data_buf) allocated by the
 * producer. Ownership transfers to the consumer at pop time; consumer
 * is responsible for freeing data_buf (or transferring ownership
 * elsewhere, as drain_rx does to StreamChunk).
 *
 * spsc_ring_destroy walks any unread entries and frees the data_buf of
 * those that own one (data_length > 0) to avoid leaks on shutdown.
 *
 * Copyright (c) 2026, aiopquic contributors. BSD-3-Clause license.
 */

#ifndef AIOPQUIC_SPSC_RING_H
#define AIOPQUIC_SPSC_RING_H

#include <stdint.h>
#include <stddef.h>
#include <stdatomic.h>
#include <string.h>
#include <stdlib.h>
#include <pthread.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Default SPSC ring capacity (entries — must be power of 2).
 *
 * Sized for a worst-case burst of stream-related events between
 * picoquic worker thread pushes and asyncio drain_rx cycles. Each
 * STREAM_DATA / STREAM_FIN frame received generates one event; the
 * Python consumer's drain interval (1 asyncio tick) can be on the
 * order of hundreds of microseconds under load, during which the
 * picoquic worker can push hundreds of thousands of events at
 * multi-Gbps line rate with a stream-churn-heavy workload.
 *
 * 262144 (256K) entries. At ~64 B per entry that's ~16 MiB per ring.
 * Empirically required for 1.5–2 Gbps mp-loopback with -g 120 -P 2
 * -s 1024 (aiomoqt PublishedTrack pattern). Smaller (4096–65536)
 * caused silent stream-data event drops when consumer idle windows
 * collided with arrival bursts — the dropped events meant Python
 * never learned the bytes had arrived in sc->rx, so short streams
 * whose only notifications fell in the overflow window appeared
 * lost (entire streams missing from the receiver's stream dict).
 */
#define SPSC_RING_DEFAULT_CAPACITY  262144
#define SPSC_CACHELINE              64

typedef enum {
    SPSC_EVT_STREAM_DATA = 0,
    SPSC_EVT_STREAM_FIN = 1,
    SPSC_EVT_STREAM_RESET = 2,
    SPSC_EVT_STOP_SENDING = 3,
    SPSC_EVT_CLOSE = 4,                    /* data = the peer's reason phrase, if any;
                                              see AIOPQUIC_CLOSE_LOCAL */
    SPSC_EVT_APP_CLOSE = 5,                /* data = the peer's reason phrase, if any */
    SPSC_EVT_READY = 6,
    SPSC_EVT_ALMOST_READY = 7,
    SPSC_EVT_DATAGRAM = 8,
    SPSC_EVT_DATAGRAM_ACKED = 9,
    SPSC_EVT_DATAGRAM_LOST = 10,
    SPSC_EVT_PATH_AVAILABLE = 11,
    SPSC_EVT_PATH_SUSPENDED = 12,
    SPSC_EVT_PATH_DELETED = 13,
    SPSC_EVT_PACING_CHANGED = 14,
    SPSC_EVT_STREAM_TX_DRAINED = 15,    /* edge: sc->tx had a waiter and worker just drained */
    SPSC_EVT_DATAGRAM_TX_DRAINED = 19,  /* edge: per-cnx datagram TX record ring
                                           had a blocked writer (drain_pending)
                                           and the worker just popped a record.
                                           cnx field = picoquic_cnx_t*. */
    SPSC_EVT_TX_EVENT_RING_DRAINED = 16, /* edge: connection-global TX event ring
                                            fill dropped below low_water while a
                                            Python writer had armed
                                            tx_event_ring_drain_pending. Fired by
                                            worker CAS-clear pattern, mirrors the
                                            per-stream STREAM_TX_DRAINED design
                                            but tracks the SPSC ring count, not
                                            per-sc byte ring fullness. */
    SPSC_EVT_WT_STREAM_DESTROY = 18,    /* WT-side parallel of STREAM_DESTROY:
                                           pushed from picohttp_callback_free
                                           with stream_ctx = session ptr for
                                           dispatcher routing, stream_id = sid.
                                           Surfaced to user code (no internal
                                           destroy — LINK_RELEASE owns the sc
                                           ref drop) so WebTransportSession can
                                           pop its per-stream dicts. */
    SPSC_EVT_STREAM_DESTROY = 17,       /* Cython-internal: pushed by the worker
                                           after the LAST RX event on a raw-QUIC
                                           stream whose sc->tx is NULL (i.e.
                                           pure receiver, no send-side state).
                                           SPSC FIFO order guarantees drain_rx
                                           has popped every preceding
                                           STREAM_DATA/FIN/RESET for this stream
                                           and drained sc->rx before destroy
                                           runs. Mirrors SPSC_EVT_WT_STREAM_LINK_RELEASE
                                           for raw QUIC. entry.stream_ctx = sc;
                                           not exposed to Python. */
    SPSC_EVT_CNX_STACK = 20,            /* Single-port dispatch: pushed once per
                                           connection when the worker routes it,
                                           ahead of any other event for that cnx.
                                           cnx field = picoquic_cnx_t*;
                                           is_fin = 1 for h3/WebTransport,
                                           0 for raw QUIC. Payload:
                                           aiopquic_cnx_snapshot_t. */
    SPSC_EVT_CNX_SNAPSHOT = 21,         /* Answer to SPSC_EVT_TX_CNX_REFRESH.
                                           cnx field = picoquic_cnx_t*;
                                           payload: aiopquic_cnx_snapshot_t.
                                           Consumed by drain_rx into the
                                           per-cnx snapshot cache. */
    SPSC_EVT_CNX_DELETED = 22,          /* picoquic deleted the connection: the
                                           last event that carries its handle.
                                           drain_rx drops its snapshot and
                                           hands the event on only under
                                           single-port dispatch. */
    SPSC_EVT_PATH_MTU_CHANGED = 23,     /* The default path's send_mtu changed.
                                           stream_id = unique path id;
                                           error_code = changes so far << 32
                                           | previous << 16 | new. */

    /* Legacy push-model byte-bearing events (SPSC_EVT_TX_STREAM_DATA=128,
     * SPSC_EVT_TX_STREAM_FIN=129) were removed in 0.3.5. Production code
     * uses the pull-model path (per-stream sc->tx ring + MARK_ACTIVE event);
     * tests use TransportContext.tx_send_stream which composes the same
     * primitives. Codepoints 128 and 129 are reserved-unused for one
     * release cycle to avoid silent re-use confusion.
     *
     * SPSC_EVT_TX_DATAGRAM = 130 (push-model datagram: payload rode the
     * shared TX event ring into picoquic_queue_datagram_frame's uncapped
     * malloc'd list) was retired with the pull-model datagram path —
     * see SPSC_EVT_TX_MARK_DATAGRAM_READY. Reserved-unused. */
    SPSC_EVT_TX_CLOSE = 131,
    SPSC_EVT_TX_STREAM_RESET = 132,
    SPSC_EVT_TX_STOP_SENDING = 133,
    SPSC_EVT_TX_MARK_ACTIVE = 134,
    SPSC_EVT_TX_CONNECT = 135,

    /* WebTransport-side TX commands (asyncio → picoquic). cnx field
     * carries aiopquic_wt_session_t* for these; the loop callback
     * downcasts and invokes the appropriate picowt_* function. */
    SPSC_EVT_TX_WT_OPEN = 136,          /* picowt_prepare_client_cnx + picowt_connect */
    SPSC_EVT_TX_WT_CREATE_STREAM = 137, /* picowt_create_local_stream; see AIOPQUIC_WT_CREATE_* */
    SPSC_EVT_TX_WT_CLOSE = 138,         /* picowt_send_close_session_message */
    SPSC_EVT_TX_WT_DRAIN = 139,         /* picowt_send_drain_session_message */
    SPSC_EVT_TX_WT_RESET_STREAM = 140,  /* picowt_reset_stream, else picoquic_reset_stream; send side only */
    SPSC_EVT_TX_WT_DEREGISTER = 141,    /* picowt_deregister + free wt_session */
    SPSC_EVT_TX_WT_STOP_SENDING = 142,  /* picoquic_stop_sending; receive side only */

    /* Flow-control dispatch (asyncio → picoquic worker). picoquic's
     * picoquic_open_flow_control / picoquic_set_app_flow_control APIs
     * are thread-bound to the picoquic worker (PICOQUIC_THREAD_CHECK),
     * so the asyncio thread must dispatch them via the TX SPSC ring.
     * - error_code field carries the new max_data limit for OPEN.
     * - is_fin field carries the use_app_flow_control flag for SET. */
    SPSC_EVT_TX_OPEN_FLOW_CONTROL = 143,
    SPSC_EVT_TX_SET_APP_FLOW_CONTROL = 144,

    /* WT session termination walk: §6 resets / stop-sendings in each
     * stream's own direction, then per-stream wt_link release, as in
     * TX_WT_DEREGISTER's step 1. Pushed on local close, on SESSION_CLOSED,
     * and when a peer stream arrives after the close. The session object
     * survives so the Python wrapper's __dealloc__ can later push
     * TX_WT_DEREGISTER for full teardown. */
    SPSC_EVT_TX_WT_SESSION_CLEANUP = 145,

    /* Pull-model datagram TX (asyncio → picoquic worker). Producer has
     * already committed a record to the per-connection
     * aiopquic_dgram_buf_t; this event registers the ring for the cnx
     * (worker cnx→ring table, idempotent) and calls
     * picoquic_mark_datagram_ready. entry.stream_ctx carries the
     * aiopquic_dgram_buf_t*; no payload rides the event ring. */
    SPSC_EVT_TX_MARK_DATAGRAM_READY = 146,

    /* Snapshot request (asyncio → picoquic worker). picoquic cnx state is
     * owned by the worker and freed there, so asyncio never reads it;
     * the worker answers with SPSC_EVT_CNX_SNAPSHOT for a live cnx. */
    SPSC_EVT_TX_CNX_REFRESH = 147,

    /* Pull-model datagram TX for a WebTransport session (asyncio →
     * picoquic worker). The producer has committed a record to the
     * session's aiopquic_dgram_buf_t; this event hands the ring to the
     * session and arms h3zero's datagram scheduler for its control
     * stream. entry.stream_ctx carries the aiopquic_wt_session_t*,
     * entry.error_code the ring pointer, entry.stream_id the control
     * stream id. */
    SPSC_EVT_TX_MARK_WT_DATAGRAM_READY = 148,

    /* Stream priority (asyncio → picoquic worker). RFC 9000 §2.3: a QUIC
     * implementation SHOULD let the application say how streams relate
     * in priority; picoquic takes a uint8 per stream, 0 highest,
     * PICOQUIC_DEFAULT_STREAM_PRIORITY (9) the default. entry.stream_id
     * is the stream, entry.error_code the priority. The WT twin carries
     * a wt_session pointer in entry.cnx instead of a picoquic_cnx_t. */
    SPSC_EVT_TX_SET_STREAM_PRIORITY = 149,
    SPSC_EVT_TX_WT_SET_STREAM_PRIORITY = 150,
    SPSC_EVT_TX_WT_FIN = 151,           /* FIN the CONNECT stream, answering a peer close */

    /* Python's reference to a datagram record ring (asyncio → picoquic
     * worker). A MARK carries the ring without a reference, so the
     * release rides behind every MARK queued before it. entry.stream_ctx
     * carries the aiopquic_dgram_buf_t*; entry.cnx the raw cnx whose
     * table entry goes with it while it still holds this ring, NULL for
     * a WebTransport session's ring. Handled ahead of the stale-cnx
     * guard; cnx is only a table key. */
    SPSC_EVT_TX_DGRAM_RING_RELEASE = 152,

    /* Datagram priority against streams on one connection (asyncio →
     * picoquic worker), entry.error_code the priority; same scale as
     * stream priority. The WT twin carries a wt_session pointer in
     * entry.cnx and sets the session's connection. */
    SPSC_EVT_TX_SET_DATAGRAM_PRIORITY = 153,
    SPSC_EVT_TX_WT_SET_DATAGRAM_PRIORITY = 154,

    /* New-connection limit (asyncio → picoquic worker), entry.error_code
     * the limit; no cnx. */
    SPSC_EVT_TX_SET_MAX_CONNECTIONS = 155,

    /* Stream chain (asyncio → picoquic worker): aiopquic_chain_join
     * with the aiopquic_stream_chain_arg_t in data_buf and the stream's
     * sc, referenced, in entry.stream_ctx. The WT twin carries a
     * wt_session pointer in entry.cnx. */
    SPSC_EVT_TX_SET_STREAM_CHAIN = 156,
    SPSC_EVT_TX_WT_SET_STREAM_CHAIN = 157,

    /* Congestion control of one connection (asyncio → picoquic worker):
     * entry.error_code the picoquic_congestion_algorithm_t*, entry.stream_id
     * the option string (0 for none), owned by the TransportContext. The WT
     * twin carries a wt_session pointer in entry.cnx. */
    SPSC_EVT_TX_SET_CC_ALGORITHM = 158,
    SPSC_EVT_TX_WT_SET_CC_ALGORITHM = 159,

    /* MARK_ACTIVE for each stream of an aiopquic_mark_batch_t in
     * entry.stream_ctx (one fanout() or fanout_open() call); the worker
     * frees it. */
    SPSC_EVT_TX_MARK_ACTIVE_BATCH = 160,

    /* WebTransport (H3) — picoquic thread → asyncio thread. The
     * `cnx` field carries the picoquic_cnx_t*; `stream_id` is the
     * WT control stream for session events, or the WT stream for
     * stream events. error_code carries WT error code for refused/
     * closed/reset/stop_sending. data_buf carries reason text for
     * close events, payload for stream/datagram events. */
    SPSC_EVT_WT_SESSION_READY = 64,        /* CONNECT accepted by peer. Payload:
                                              aiopquic_cnx_snapshot_t. */
    SPSC_EVT_WT_SESSION_REFUSED = 65,      /* CONNECT refused */
    SPSC_EVT_WT_SESSION_CLOSED = 66,       /* session ended; is_fin = AIOPQUIC_WT_CLOSE_* source,
                                              data = the reason */
    SPSC_EVT_WT_SESSION_DRAINING = 67,     /* DRAIN_WEBTRANSPORT_SESSION received */
    SPSC_EVT_WT_STREAM_DATA = 68,          /* data on a WT stream */
    SPSC_EVT_WT_STREAM_FIN = 69,           /* FIN on a WT stream */
    SPSC_EVT_WT_STREAM_RESET = 70,         /* peer reset a WT stream */
    SPSC_EVT_WT_STOP_SENDING = 71,         /* peer asked us to stop sending */
    SPSC_EVT_WT_DATAGRAM = 72,             /* WT datagram received */
    SPSC_EVT_WT_NEW_STREAM = 73,           /* peer opened a new WT stream */
    SPSC_EVT_WT_STREAM_CREATED = 74,       /* ack of TX_WT_CREATE_STREAM
                                              with assigned stream_id */
    SPSC_EVT_WT_NEW_SESSION = 75,          /* server-side: peer's CONNECT
                                              accepted; new WT session
                                              created. data = path bytes;
                                              cnx = picoquic_cnx_t*;
                                              stream_ctx = aiopquic_wt_session_t* */
    SPSC_EVT_WT_STREAM_LINK_RELEASE = 76,  /* Cython-internal: pushed by
                                              picohttp_callback_free as the
                                              LAST event for a stream so the
                                              SPSC ring's FIFO ordering
                                              ensures Python drains all
                                              pending STREAM_DATA/FIN/RESET
                                              for this stream before drain_rx
                                              calls aiopquic_wt_stream_link_destroy.
                                              data_buf = link*; not exposed
                                              to Python. */
    SPSC_EVT_WT_CNX_CLOSED = 77,           /* WT client cnx gone: close, application close or
                                              stateless reset; error_code = the peer's code,
                                              is_fin = AIOPQUIC_WT_CLOSE_* source */
} spsc_event_type_t;

/* is_fin flag on CLOSE, WT_SESSION_CLOSED and WT_CNX_CLOSED: the stack closed
 * the connection itself (idle timeout, a protocol error it raised) and the
 * peer sent no code; error_code = picoquic's local error, data = its name. */
#define AIOPQUIC_CLOSE_LOCAL 0x80

/* TX_WT_CREATE_STREAM: is_fin carries these flags, aux the stream ring capacity,
 * error_code the priority + 1 (0 for none), data the stream's first bytes,
 * behind an aiopquic_stream_chain_arg_t with AIOPQUIC_WT_CREATE_CHAIN. */
#define AIOPQUIC_WT_CREATE_BIDIR 0x01
#define AIOPQUIC_WT_CREATE_FIN   0x02
#define AIOPQUIC_WT_CREATE_CHAIN 0x04

/* Payload of SET_STREAM_CHAIN; also of a MARK_ACTIVE that sets the chain. */
typedef struct {
    uint64_t chain_id;
    uint64_t chain_order;
} aiopquic_stream_chain_arg_t;

typedef struct {
    uint64_t    stream_id;
    uint32_t    event_type;
    uint32_t    data_length;
    uint8_t     is_fin;
    uint8_t     reserved[3];
    uint32_t    aux;            /* event argument: reliable size of a stream reset */
    void*       data_buf;       /* owned malloc'd payload (NULL if no data) */
    void*       cnx;
    void*       stream_ctx;
    uint64_t    error_code;
} spsc_entry_t;

typedef struct {
    _Alignas(SPSC_CACHELINE) _Atomic(uint64_t) tail;
    char _pad_tail[SPSC_CACHELINE - sizeof(_Atomic(uint64_t))];

    _Alignas(SPSC_CACHELINE) _Atomic(uint64_t) head;
    char _pad_head[SPSC_CACHELINE - sizeof(_Atomic(uint64_t))];

    /* Running total of data_length across all in-flight entries.
     * Tracked at push (+= data_len on the data-carrying push path)
     * and pop (-= entry->data_length before free). Bytes-aware
     * companion to spsc_ring_count() for latency-targeted callers
     * that need to bound queue depth in bytes rather than events. */
    _Alignas(SPSC_CACHELINE) _Atomic(uint64_t) bytes_pending;
    char _pad_bytes[SPSC_CACHELINE - sizeof(_Atomic(uint64_t))];

    uint32_t    capacity;
    uint32_t    mask;
    spsc_entry_t* entries;
} spsc_ring_t;


static inline spsc_ring_t* spsc_ring_create(uint32_t capacity) {
    if ((capacity & (capacity - 1)) != 0) return NULL;

    spsc_ring_t* ring = (spsc_ring_t*)aligned_alloc(SPSC_CACHELINE, sizeof(spsc_ring_t));
    if (!ring) return NULL;

    memset(ring, 0, sizeof(*ring));
    ring->capacity = capacity;
    ring->mask = capacity - 1;
    ring->entries = (spsc_entry_t*)calloc(capacity, sizeof(spsc_entry_t));
    if (!ring->entries) {
        free(ring);
        return NULL;
    }

    atomic_store_explicit(&ring->head, 0, memory_order_relaxed);
    atomic_store_explicit(&ring->tail, 0, memory_order_relaxed);
    atomic_store_explicit(&ring->bytes_pending, 0, memory_order_relaxed);
    return ring;
}

/* Destroy a ring buffer; frees the data_buf of pending entries that own
 * one. Borrowed pointers (data_length == 0) belong elsewhere, as in
 * spsc_ring_pop. */
static inline void spsc_ring_destroy(spsc_ring_t* ring) {
    if (!ring) return;
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_relaxed);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
    while (head < tail) {
        spsc_entry_t* e = &ring->entries[head & ring->mask];
        if (e->data_buf && e->data_length > 0) {
            free(e->data_buf);
            e->data_buf = NULL;
        }
        head++;
    }
    free(ring->entries);
    free(ring);
}

static inline uint32_t spsc_ring_count(spsc_ring_t* ring) {
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_acquire);
    return (uint32_t)(tail - head);
}

static inline uint64_t spsc_ring_bytes_pending(spsc_ring_t* ring) {
    return atomic_load_explicit(&ring->bytes_pending, memory_order_acquire);
}

static inline int spsc_ring_full(spsc_ring_t* ring) {
    return spsc_ring_count(ring) >= ring->capacity;
}

static inline int spsc_ring_empty(spsc_ring_t* ring) {
    return spsc_ring_count(ring) == 0;
}

/*
 * Push an entry with payload data into the ring (PRODUCER only).
 * If data_len > 0, allocates a fresh buffer, copies data into it,
 * and stores the buffer pointer in the entry's data_buf. Ownership
 * transfers to the consumer at pop time.
 *
 * Returns 0 on success, -1 if the ring is full (allocated buffer is freed),
 * -2 on allocation failure.
 */
static inline int spsc_ring_push(spsc_ring_t* ring, const spsc_entry_t* entry,
                                  const uint8_t* data, uint32_t data_len) {
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);

    if (tail - head >= ring->capacity) {
        return -1;
    }

    void* buf = NULL;
    if (data && data_len > 0) {
        buf = malloc(data_len);
        if (!buf) {
            return -2;
        }
        memcpy(buf, data, data_len);
    }

    uint32_t slot = (uint32_t)(tail & ring->mask);
    spsc_entry_t* e = &ring->entries[slot];
    *e = *entry;
    e->data_buf = buf;
    e->data_length = (buf ? data_len : 0);

    if (e->data_length > 0) {
        atomic_fetch_add_explicit(&ring->bytes_pending,
                                   (uint64_t)e->data_length,
                                   memory_order_relaxed);
    }

    /* Release: ensure entry + buf writes are visible before tail advances. */
    atomic_store_explicit(&ring->tail, tail + 1, memory_order_release);
    return 0;
}

/*
 * Push with a BORROWED data_buf pointer (no malloc, no memcpy). The
 * caller-supplied entry.data_buf is preserved as-is in the ring slot.
 * Used by the WT path where the entry carries a pointer to a
 * per-stream aiopquic_stream_ctx_t whose lifetime exceeds the ring
 * entry's. Consumer MUST NOT call spsc_ring_pop without first zeroing
 * the borrowed pointer, OR data_length must be 0 (the convention spsc_
 * ring_pop honors: only free when data_length > 0).
 */
static inline int spsc_ring_push_borrowed(spsc_ring_t* ring,
                                           const spsc_entry_t* entry) {
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_acquire);

    if (tail - head >= ring->capacity) {
        return -1;
    }

    uint32_t slot = (uint32_t)(tail & ring->mask);
    spsc_entry_t* e = &ring->entries[slot];
    *e = *entry;
    /* data_buf is preserved from entry; data_length must be 0 to
     * signal "borrowed pointer; do not free on pop" (see _pop). */

    atomic_store_explicit(&ring->tail, tail + 1, memory_order_release);
    return 0;
}

/*
 * Peek at the next entry to read (CONSUMER only). Pointer remains
 * stable until spsc_ring_pop() is called.
 */
static inline spsc_entry_t* spsc_ring_peek(spsc_ring_t* ring) {
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_relaxed);
    uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_acquire);

    if (head >= tail) {
        return NULL;
    }

    return &ring->entries[head & ring->mask];
}

/*
 * Get pointer to the data associated with an entry (CONSUMER only).
 * Valid until spsc_ring_pop() (consumer free policy permitting).
 */
static inline const uint8_t* spsc_ring_entry_data(spsc_ring_t* ring,
                                                    const spsc_entry_t* entry) {
    (void)ring;
    return (const uint8_t*)entry->data_buf;
}

/*
 * Pop (consume) the next entry (CONSUMER only).
 * Caller takes ownership of entry->data_buf BEFORE calling pop, OR
 * passes free_data=1 to have the ring free it here. Use free_data=0
 * (and call spsc_ring_take_data first) when transferring ownership
 * (e.g., to a Python StreamChunk).
 */
static inline void spsc_ring_pop(spsc_ring_t* ring) {
    uint64_t head = atomic_load_explicit(&ring->head, memory_order_relaxed);
    spsc_entry_t* e = &ring->entries[head & ring->mask];
    /* Free only when the buffer was malloc'd by spsc_ring_push (which
     * sets data_length > 0). WT borrowed pointers carry
     * data_length=0 — the per-stream aiopquic_stream_ctx_t in
     * data_buf is owned by the WT session, not the ring entry, and
     * must outlive the entry. */
    if (e->data_buf && e->data_length > 0) {
        atomic_fetch_sub_explicit(&ring->bytes_pending,
                                   (uint64_t)e->data_length,
                                   memory_order_relaxed);
        free(e->data_buf);
        e->data_buf = NULL;
    }
    /* Release: ensure consumer is done reading before advancing head. */
    atomic_store_explicit(&ring->head, head + 1, memory_order_release);
}

/*
 * Take ownership of an entry's data_buf (CONSUMER only).
 * Returns the pointer and zeros it on the entry so spsc_ring_pop
 * won't free it. Caller becomes responsible for free().
 */
static inline void* spsc_ring_take_data(spsc_entry_t* entry) {
    void* p = entry->data_buf;
    entry->data_buf = NULL;
    entry->data_length = 0;
    return p;
}

/* Push a simple event with no data (PRODUCER only). */
static inline int spsc_ring_push_event(spsc_ring_t* ring,
                                        uint32_t event_type,
                                        uint64_t stream_id,
                                        void* cnx,
                                        uint64_t error_code) {
    spsc_entry_t entry = {0};
    entry.event_type = event_type;
    entry.stream_id = stream_id;
    entry.cnx = cnx;
    entry.error_code = error_code;
    return spsc_ring_push(ring, &entry, NULL, 0);
}

static inline int spsc_ring_push_stream_data(spsc_ring_t* ring,
                                              uint64_t stream_id,
                                              const uint8_t* data,
                                              uint32_t length,
                                              int is_fin,
                                              void* cnx,
                                              void* stream_ctx) {
    spsc_entry_t entry = {0};
    entry.event_type = is_fin ? SPSC_EVT_STREAM_FIN : SPSC_EVT_STREAM_DATA;
    entry.stream_id = stream_id;
    entry.is_fin = (uint8_t)is_fin;
    entry.cnx = cnx;
    entry.stream_ctx = stream_ctx;
    return spsc_ring_push(ring, &entry, data, length);
}


/*
 * Overflow for a full ring, order-preserving. The producer uses the ring
 * only while the overflow is empty; the consumer moves overflow entries
 * back into the ring and lets the producer in again only after the last
 * one, so the ring keeps its single producer during a refill. Entries
 * keep the ring's ownership rules: an owned payload is copied into the
 * node and handed to the ring on refill, a borrowed pointer travels
 * as-is with data_length 0.
 */
typedef struct spsc_overflow_node {
    spsc_entry_t entry;
    struct spsc_overflow_node* next;
} spsc_overflow_node_t;

typedef struct {
    pthread_mutex_t lock;              /* guards the list links only */
    spsc_overflow_node_t* head;
    spsc_overflow_node_t* tail;
    _Atomic(uint64_t) depth;           /* nonzero: producer stays off the ring */
    uint64_t pushed;                   /* producer-side counters */
    uint64_t max_depth;
} spsc_overflow_t;

static inline void spsc_overflow_init(spsc_overflow_t* ovf) {
    memset(ovf, 0, sizeof(*ovf));
    pthread_mutex_init(&ovf->lock, NULL);
}

static inline void spsc_overflow_destroy(spsc_overflow_t* ovf) {
    spsc_overflow_node_t* n = ovf->head;
    while (n) {
        spsc_overflow_node_t* next = n->next;
        if (n->entry.data_buf && n->entry.data_length > 0) {
            free(n->entry.data_buf);
        }
        free(n);
        n = next;
    }
    ovf->head = NULL;
    ovf->tail = NULL;
    atomic_store_explicit(&ovf->depth, 0, memory_order_relaxed);
    pthread_mutex_destroy(&ovf->lock);
}

/* Producer. 0: pushed to the ring; 1: queued in the overflow; -2: out of
 * memory. data/data_len copy an owned payload; with data NULL the entry's
 * data_buf travels as a borrowed pointer. */
static inline int spsc_ring_push_or_overflow(spsc_ring_t* ring,
                                             spsc_overflow_t* ovf,
                                             const spsc_entry_t* entry,
                                             const uint8_t* data,
                                             uint32_t data_len) {
    if (atomic_load_explicit(&ovf->depth, memory_order_acquire) == 0) {
        int rc = (data != NULL && data_len > 0)
            ? spsc_ring_push(ring, entry, data, data_len)
            : spsc_ring_push_borrowed(ring, entry);
        if (rc == 0 || rc == -2) {
            return rc;
        }
    }
    spsc_overflow_node_t* node =
        (spsc_overflow_node_t*)malloc(sizeof(*node));
    if (!node) {
        return -2;
    }
    node->entry = *entry;
    node->next = NULL;
    if (data != NULL && data_len > 0) {
        node->entry.data_buf = malloc(data_len);
        if (!node->entry.data_buf) {
            free(node);
            return -2;
        }
        memcpy(node->entry.data_buf, data, data_len);
        node->entry.data_length = data_len;
    } else {
        node->entry.data_length = 0;
    }
    pthread_mutex_lock(&ovf->lock);
    if (ovf->tail) {
        ovf->tail->next = node;
    } else {
        ovf->head = node;
    }
    ovf->tail = node;
    pthread_mutex_unlock(&ovf->lock);
    uint64_t depth = atomic_fetch_add_explicit(&ovf->depth, 1,
                                               memory_order_release) + 1;
    ovf->pushed++;
    if (depth > ovf->max_depth) {
        ovf->max_depth = depth;
    }
    return 1;
}

/* Consumer. Moves overflow entries into the ring while there is room and
 * returns how many moved. Writing the ring here is safe: the producer
 * stays off it while depth is nonzero, and the last decrement is a
 * release that publishes the new tail. */
static inline uint32_t spsc_ring_refill_from_overflow(spsc_ring_t* ring,
                                                      spsc_overflow_t* ovf) {
    uint32_t moved = 0;
    while (atomic_load_explicit(&ovf->depth, memory_order_acquire) > 0) {
        uint64_t tail = atomic_load_explicit(&ring->tail, memory_order_relaxed);
        uint64_t head = atomic_load_explicit(&ring->head, memory_order_relaxed);
        if (tail - head >= ring->capacity) {
            break;
        }
        pthread_mutex_lock(&ovf->lock);
        spsc_overflow_node_t* node = ovf->head;
        ovf->head = node->next;
        if (ovf->head == NULL) {
            ovf->tail = NULL;
        }
        pthread_mutex_unlock(&ovf->lock);
        spsc_entry_t* e = &ring->entries[(uint32_t)(tail & ring->mask)];
        *e = node->entry;
        if (e->data_length > 0) {
            atomic_fetch_add_explicit(&ring->bytes_pending,
                                      (uint64_t)e->data_length,
                                      memory_order_relaxed);
        }
        free(node);
        atomic_store_explicit(&ring->tail, tail + 1, memory_order_release);
        atomic_fetch_sub_explicit(&ovf->depth, 1, memory_order_release);
        moved++;
    }
    return moved;
}

#ifdef __cplusplus
}
#endif

#endif /* AIOPQUIC_SPSC_RING_H */
