/*
 * stream_ctx.h — per-stream wrapper holding both TX and RX byte rings.
 *
 * picoquic gives applications a single stream_ctx slot per stream
 * (settable via picoquic_set_app_stream_ctx() or as v_stream_ctx in
 * picoquic_mark_active_stream()). For bidirectional streams we need both
 * TX and RX rings, so the slot points at this wrapper rather than at a
 * raw aiopquic_stream_buf_t. Each direction's ring is allocated lazily —
 * unidirectional streams only ever populate one side.
 *
 * Lifecycle:
 *   - First contact (RX path's first stream_data callback OR TX path's
 *     send_stream_data): aiopquic_stream_ctx_get_or_create binds a fresh
 *     wrapper to the stream slot.
 *   - aiopquic_stream_ctx_ensure_tx / _ensure_rx allocate the side ring
 *     on demand (idempotent).
 *   - The asyncio thread sets pending_destroy once the stream takes no
 *     more writes (reset, stop_sending, retired, or its connection or
 *     session closed). A FIN shows as sc->tx->fin_pending instead.
 *   - aiopquic_stream_ctx_destroy drops a reference; the last one frees
 *     both rings and the wrapper.
 *
 * All ring access remains single-producer/single-consumer per direction:
 *   TX: Python pushes, picoquic worker pops in prepare_to_send.
 *   RX: picoquic worker pushes in stream_data callback, Python pops.
 * Memory ordering is handled inside aiopquic_stream_buf_t.
 */
#pragma once

#include "stream_buf.h"
#include <stdatomic.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <time.h>

/* Inline helper for ns-resolution monotonic timestamps. CLOCK_MONOTONIC
 * is a single time-base across worker thread and asyncio thread on
 * Linux/macOS, making counter-event ordering directly comparable.
 * Defined here (rather than in callback.h) because stream_ctx.h is
 * included by callback.h — putting it here keeps the timestamp helper
 * usable from both header trees. */
static inline uint64_t aiopquic_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

typedef struct {
    aiopquic_stream_buf_t* tx;
    aiopquic_stream_buf_t* rx;
    /* Cumulative bytes Python has drained from the RX ring. Atomic
     * because the picoquic worker thread reads it from inside the
     * stream_data callback to decide when to extend MAX_STREAM_DATA,
     * while Python writes it after each drain_rx pop. Acquire/release
     * ordering ensures the worker sees Python's drain progress. */
    _Atomic(uint64_t) rx_consumed;
    /* Bytes that drain_rx has popped from sc->rx and wrapped into a
     * StreamChunk for delivery to the Python consumer, but whose
     * StreamChunk has NOT yet been released (last memoryview ref
     * dropped → __dealloc__ fired).
     *
     * Incremented by StreamChunk._wrap (asyncio thread); decremented
     * by StreamChunk.__dealloc__ (asyncio thread). Read by the picoquic
     * worker inside the SPSC_EVT_TX_OPEN_FLOW_CONTROL handler to
     * compute the effective MAX_STREAM_DATA grant:
     *   effective_free = max(0, sc->rx_buf_free - bytes_pending_release)
     * Acquire/release ordering ensures the worker sees Python's
     * release progress.
     *
     * Conflates two populations the application may produce:
     *   (1) bytes in the dispatch pipeline (parser still chewing)
     *   (2) bytes the app intentionally retained beyond delivery
     *       (archiving, deferred processing)
     * aiopquic cannot distinguish without an explicit release API
     * (deferred); both manifest as live-StreamChunk bytes and both
     * propagate as peer-side backpressure — which is correct: peer
     * flow naturally matches actual end-to-end consumption rate. */
    _Atomic(uint64_t) bytes_pending_release;
    /* Last MAX_STREAM_DATA limit advertised by the worker — kept here
     * (not in Python) so the worker-side hysteresis check needs no
     * additional state. Written only by the picoquic worker. */
    _Atomic(uint64_t) rx_credit_limit;
    /* Hysteresis gate for asyncio-side fc_credit push: peer's
     * consumed_offset (sc->rx_consumed) the last time we actually
     * pushed an SPSC_EVT_TX_OPEN_FLOW_CONTROL. Skip subsequent
     * pushes until consumed advances by at least ring_cap >> 4
     * (see _push_fc_credit in _transport.pyx). Asyncio thread
     * reads + writes; relaxed semantics OK because a missed push
     * just defers credit by one event — the next event will
     * catch up. */
    _Atomic(uint64_t) last_fc_push_consumed;
    /* Edge-triggered TX backpressure signal, armed by the asyncio
     * thread: AIOPQUIC_TX_DRAIN_NEXT, AIOPQUIC_TX_DRAIN_FULL, or a byte
     * need (see aiopquic_stream_ctx_tx_drain_need). The worker takes it
     * after each pull in prepare_to_send and emits one
     * SPSC_EVT_STREAM_TX_DRAINED when it is due; a need the ring cannot
     * meet yet is put back. 0 = unarmed. */
    _Atomic(uint32_t) tx_drain_pending;
    /* 1 while picoquic holds the stream active or a MARK_ACTIVE for it is
     * queued. Python posts MARK_ACTIVE only on its 0->1 edge; the worker
     * clears it when it parks the stream. */
    _Atomic(uint32_t) tx_armed;
    /* RX data-event coalescing: 1 while a STREAM_DATA notification for
     * this stream is outstanding on the rx_event_ring. The worker
     * CAS-arms 0->1 before pushing; losers skip the push (the
     * in-flight notification's drain pops ALL available sc->rx bytes,
     * including theirs). drain_rx clears BEFORE popping so an
     * arrival racing the pop re-arms a fresh notification. Bounds
     * data-event ring occupancy at one per live stream — ring
     * overflow (which silently DROPS notifications and strands bytes
     * in sc->rx) becomes structurally impossible for the dominant
     * event type. FIN/RESET events are never coalesced. */
    _Atomic(uint32_t) rx_event_pending;
    /* The stream takes no more writes (reset, stopped, retired, or its
     * connection or session closed); fanout() refuses it, as it does a
     * set sc->tx->fin_pending. Asyncio thread only. */
    uint8_t  pending_destroy;
    /* RESET_STREAM_AT waiting for its reliable bytes (worker only):
     * sends stop at tx_reliable_size, then the reset goes out. */
    uint8_t  tx_reset_pending;
    /* STREAM_DESTROY is queued for this sc (worker only). */
    uint8_t  retired;
    uint64_t tx_reliable_size;
    /* Stream chain membership (worker only): the chain, the next member
     * in (order, stream id) order, and whether this stream has data held
     * inactive behind the chain's active stream. */
    void*    chain;
    void*    chain_next;
    uint64_t chain_order;
    uint64_t chain_sid;
    uint8_t  chain_wt;
    uint8_t  chain_waiting;
    /* Observability counters (single-writer; relaxed semantics).
     * Aligned with the connection-global ring_event counters in
     * aiopquic_ctx_t so the SIGUSR2 dump can correlate per-stream
     * sc->tx drain activity with cnx-wide ring activity at the same
     * monotonic timestamp. */
    uint64_t cnt_drain_arms;        /* Python armed sc->tx_drain_pending */
    uint64_t cnt_drain_fires;       /* worker fired SPSC_EVT_STREAM_TX_DRAINED */
    uint64_t cnt_drain_dropped;     /* CAS won but rx_event_ring push failed → re-arm */
    uint64_t last_drain_arm_ns;     /* CLOCK_MONOTONIC of last arm */
    uint64_t last_drain_fire_ns;    /* CLOCK_MONOTONIC of last fire */
    /* Reference count for lifecycle management. Starts at 1 (the
     * "stream lifetime" ref, dropped via SPSC_EVT_STREAM_DESTROY or
     * explicit teardown). Each live StreamChunk holds +1 (so a
     * chunk outliving the stream FIN keeps sc alive for __dealloc__
     * to safely touch sc->bytes_pending_release). Each pending
     * SPSC_EVT_TX_OPEN_FLOW_CONTROL event in flight holds +1 (so
     * the worker's handler can safely deref sc even if all chunks
     * dealloc'd after the push).
     *
     * aiopquic_stream_ctx_destroy (the public free entry point) is
     * the unref operation: decrements refcount and frees only when
     * the count hits zero. All call sites can use destroy() with
     * "drop my reference" semantics. */
    _Atomic(uint32_t) refcount;
    /* A STREAM_TX_DRAINED the RX event push refused (worker only): the sc
     * is linked on its ctx's drain_owed with a reference until the event
     * is posted, with the event's stream id, cnx handle and stream_ctx. */
    void*    drain_owed_next;
    void*    drain_owed_cnx;
    void*    drain_owed_ctx;
    uint64_t drain_owed_sid;
    uint8_t  drain_owed;
} aiopquic_stream_ctx_t;

/* Global lifecycle counters (process-wide). Used by dump_counters() to
 * detect sc leaks: cnt_sc_created - cnt_sc_destroyed = live sc count.
 * Single-writer-per-cell is NOT true here (multi-cnx), so atomic.
 * Single-TU build (_transport.c) lets us define storage directly. */
static _Atomic(uint64_t) aiopquic_cnt_sc_created = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_destroyed = 0;
static _Atomic(int64_t)  aiopquic_cnt_chunks_alive = 0;

static inline void aiopquic_chunks_alive_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_chunks_alive, 1,
                               memory_order_relaxed);
}
/* Aggregate TX data-ring byte flow (process-wide). pushed is
 * incremented by the Cython push sites (asyncio thread) on every
 * successful sc->tx commit; pulled by the worker prepare/provide
 * drain paths (one counter per transport context, below);
 * discarded by stream_ctx final-free when an sc->tx ring still
 * holds bytes (reset/abandon — those bytes will never be pulled).
 * Live queued bytes across all streams and transports:
 *   queued = pushed - pulled - discarded
 * This is the primitive behind the aiopquic aggregate TX gate
 * (QuicConfiguration.tx_max_queued_bytes). Per-stream caps are
 * structurally bypassed by short-stream churn — each fresh stream
 * resets the per-stream budget — so saturation hardening needs an
 * aggregate measure that survives stream rollover. */
static _Atomic(uint64_t) aiopquic_cnt_tx_data_bytes_pushed = 0;
static _Atomic(uint64_t) aiopquic_cnt_tx_data_bytes_discarded = 0;

/* Pulled bytes, one slot per transport context, each on its own
 * 128-byte line (Apple Silicon's line; on x86 the pair the adjacent-line
 * prefetcher fetches together). The context's worker is the only writer,
 * so a pull is a plain load and store. Contexts beyond the table share
 * the last slot with atomic adds. A slot keeps its total when released
 * and its next owner adds to it, so the sum never goes back. */
#define AIOPQUIC_TX_PULL_SLOTS 64
#define AIOPQUIC_TX_PULL_SHARED AIOPQUIC_TX_PULL_SLOTS
typedef struct {
    _Alignas(128) _Atomic(uint64_t) v;
} aiopquic_tx_pull_slot_t;
static aiopquic_tx_pull_slot_t aiopquic_tx_pull_slots[AIOPQUIC_TX_PULL_SLOTS + 1];
/* Slots the reader sums: one past the highest ever claimed. */
static _Atomic(uint32_t) aiopquic_tx_pull_hi = 0;
static uint64_t aiopquic_tx_pull_owned = 0;   /* under the lock */
static pthread_mutex_t aiopquic_tx_pull_lock = PTHREAD_MUTEX_INITIALIZER;

static inline uint32_t aiopquic_tx_pull_slot_claim(void) {
    uint32_t i = AIOPQUIC_TX_PULL_SHARED;
    pthread_mutex_lock(&aiopquic_tx_pull_lock);
    if (~aiopquic_tx_pull_owned) {
        i = (uint32_t)__builtin_ctzll(~aiopquic_tx_pull_owned);
        aiopquic_tx_pull_owned |= 1ULL << i;
    }
    if (i + 1 > atomic_load_explicit(&aiopquic_tx_pull_hi,
                                     memory_order_relaxed)) {
        atomic_store_explicit(&aiopquic_tx_pull_hi, i + 1,
                              memory_order_release);
    }
    pthread_mutex_unlock(&aiopquic_tx_pull_lock);
    return i;
}

/* Only once the owner's worker has stopped for good. */
static inline void aiopquic_tx_pull_slot_release(uint32_t i) {
    if (i >= AIOPQUIC_TX_PULL_SLOTS) return;
    pthread_mutex_lock(&aiopquic_tx_pull_lock);
    aiopquic_tx_pull_owned &= ~(1ULL << i);
    pthread_mutex_unlock(&aiopquic_tx_pull_lock);
}

/* The slot owner's worker only. */
static inline void aiopquic_tx_pulled_add(uint32_t slot, uint64_t n) {
    _Atomic(uint64_t)* v = &aiopquic_tx_pull_slots[slot].v;
    if (__builtin_expect(slot != AIOPQUIC_TX_PULL_SHARED, 1)) {
        atomic_store_explicit(
            v, atomic_load_explicit(v, memory_order_relaxed) + n,
            memory_order_relaxed);
    } else {
        atomic_fetch_add_explicit(v, n, memory_order_relaxed);
    }
}

static inline void aiopquic_tx_data_bytes_pushed_add(uint64_t n) {
    atomic_fetch_add_explicit(&aiopquic_cnt_tx_data_bytes_pushed, n,
                               memory_order_relaxed);
}
static inline uint64_t aiopquic_tx_data_bytes_pushed_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_tx_data_bytes_pushed,
                                 memory_order_relaxed);
}
/* Every slot only grows, so the sum trails the true total by the pulls
 * in progress and never leads it. */
static inline uint64_t aiopquic_tx_data_bytes_pulled_load(void) {
    uint32_t hi = atomic_load_explicit(&aiopquic_tx_pull_hi,
                                       memory_order_acquire);
    uint64_t sum = 0;
    for (uint32_t i = 0; i < hi; i++) {
        sum += atomic_load_explicit(&aiopquic_tx_pull_slots[i].v,
                                    memory_order_relaxed);
    }
    return sum;
}
static inline uint64_t aiopquic_tx_data_bytes_discarded_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_tx_data_bytes_discarded,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_tx_data_bytes_queued(void) {
    uint64_t consumed = aiopquic_tx_data_bytes_pulled_load()
                      + aiopquic_tx_data_bytes_discarded_load();
    uint64_t pushed = aiopquic_tx_data_bytes_pushed_load();
    return (pushed > consumed) ? (pushed - consumed) : 0;
}

static inline void aiopquic_chunks_alive_dec(void) {
    atomic_fetch_sub_explicit(&aiopquic_cnt_chunks_alive, 1,
                               memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_created_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_created,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_destroyed_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_destroyed,
                                 memory_order_relaxed);
}
static inline int64_t aiopquic_cnt_chunks_alive_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_chunks_alive,
                                 memory_order_relaxed);
}

/* Per-site sc create/ref/destroy counters for Python-side call sites
 * (added 2026-06-06). C-side counters live on aiopquic_ctx_t (per cnx).
 * Process-wide here because chunk dealloc, rx_event drain, and the
 * Python create/destroy helpers don't reliably have ctx in scope.
 * Invariant at process end:
 *   sc_created == sc_destroyed
 *   (cnt_sc_create_raw_quic + cnt_sc_create_wt_link + cnt_sc_create_python_helper
 *    + cnt_sc_ref_fc_credit + cnt_sc_ref_chunk_wrap)
 *   == (cnt_sc_destroy_wt_link + cnt_sc_destroy_fc_credit_pushfail
 *       + cnt_sc_destroy_fc_credit_worker + cnt_sc_destroy_fc_credit_dead_cnx
 *       + cnt_sc_destroy_chunk_dealloc + cnt_sc_destroy_rx_event
 *       + cnt_sc_destroy_python_helper) */
static _Atomic(uint64_t) aiopquic_cnt_sc_ref_chunk_wrap = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_destroy_chunk_dealloc = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_destroy_rx_event = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_create_python_helper = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_destroy_python_helper = 0;

static inline void aiopquic_cnt_sc_ref_chunk_wrap_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_ref_chunk_wrap, 1,
                               memory_order_relaxed);
}
static inline void aiopquic_cnt_sc_destroy_chunk_dealloc_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_destroy_chunk_dealloc, 1,
                               memory_order_relaxed);
}
static inline void aiopquic_cnt_sc_destroy_rx_event_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_destroy_rx_event, 1,
                               memory_order_relaxed);
}
static inline void aiopquic_cnt_sc_create_python_helper_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_create_python_helper, 1,
                               memory_order_relaxed);
}
static inline void aiopquic_cnt_sc_destroy_python_helper_inc(void) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_destroy_python_helper, 1,
                               memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_ref_chunk_wrap_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_ref_chunk_wrap,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_destroy_chunk_dealloc_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_destroy_chunk_dealloc,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_destroy_rx_event_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_destroy_rx_event,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_create_python_helper_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_create_python_helper,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_destroy_python_helper_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_destroy_python_helper,
                                 memory_order_relaxed);
}

/* sc->rx byte-ring in-flight tracker. Worker thread bumps on push;
 * Cython asyncio drain bumps on pop. Delta = bytes currently sitting
 * in sc->rx rings across ALL streams in the process. Reveals when
 * the RX ring layer is accumulating (consumer stalled) vs not. */
static _Atomic(uint64_t) aiopquic_cnt_sc_rx_bytes_pushed = 0;
static _Atomic(uint64_t) aiopquic_cnt_sc_rx_bytes_popped = 0;

static inline void aiopquic_sc_rx_bytes_pushed_add(uint64_t n) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_rx_bytes_pushed, n,
                               memory_order_relaxed);
}
static inline void aiopquic_sc_rx_bytes_popped_add(uint64_t n) {
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_rx_bytes_popped, n,
                               memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_rx_bytes_pushed_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_rx_bytes_pushed,
                                 memory_order_relaxed);
}
static inline uint64_t aiopquic_cnt_sc_rx_bytes_popped_load(void) {
    return atomic_load_explicit(&aiopquic_cnt_sc_rx_bytes_popped,
                                 memory_order_relaxed);
}

static inline aiopquic_stream_ctx_t* aiopquic_stream_ctx_create(void) {
    aiopquic_stream_ctx_t* sc = (aiopquic_stream_ctx_t*)calloc(
        1, sizeof(aiopquic_stream_ctx_t));
    if (sc) {
        /* Initial "stream lifetime" reference. Released by either
         * SPSC_EVT_STREAM_DESTROY (raw QUIC pure receiver), the WT
         * link-release path, or any explicit Python stream_ctx_destroy
         * call. Additional refs come and go via _ref/_destroy as
         * StreamChunks are created and freed. */
        atomic_store_explicit(&sc->refcount, 1, memory_order_relaxed);
        atomic_fetch_add_explicit(&aiopquic_cnt_sc_created, 1,
                                   memory_order_relaxed);
    }
    return sc;
}

/* Take an additional reference. Called when a StreamChunk wraps
 * bytes whose lifetime might exceed the stream's, or when an SPSC
 * event is queued whose handler needs sc to still be alive when
 * it runs. */
static inline void aiopquic_stream_ctx_ref(aiopquic_stream_ctx_t* sc) {
    if (!sc) return;
    atomic_fetch_add_explicit(&sc->refcount, 1, memory_order_acquire);
}

/* tx_drain_pending values. Above AIOPQUIC_TX_DRAIN_FULL the value is a
 * need: wake once sc->tx has that many bytes free. */
#define AIOPQUIC_TX_DRAIN_NEXT 1u   /* wake on the next pull */
#define AIOPQUIC_TX_DRAIN_FULL 2u   /* the same, armed by a full send */

/* Python-side arm for the per-stream sc->tx drain signal. Mirrors
 * the connection-global aiopquic_arm_tx_event_ring_drain_pending in
 * callback.h. Use when the Python writer wants to wait for sc->tx
 * to drain at a soft threshold (e.g. a byte-budget cap below the
 * hard sc->tx ring capacity) rather than waiting for the natural
 * BufferError at full capacity. */
static inline void aiopquic_set_tx_data_drain_pending(
        aiopquic_stream_ctx_t* sc) {
    if (!sc) return;
    sc->cnt_drain_arms++;
    sc->last_drain_arm_ns = aiopquic_now_ns();
    (void)atomic_exchange_explicit(&sc->tx_drain_pending,
                                   AIOPQUIC_TX_DRAIN_NEXT,
                                   memory_order_acq_rel);
}

static inline void aiopquic_clear_tx_data_drain_pending(
        aiopquic_stream_ctx_t* sc) {
    if (!sc) return;
    atomic_store_explicit(&sc->tx_drain_pending, 0,
                          memory_order_release);
}

/* Arms meet by these rules. FULL is replaced only by the need of the
 * writer whose send armed it (aiopquic_stream_ctx_tx_drain_size_full);
 * where it meets any other arm it becomes NEXT, so a parked writer's
 * smaller need is never traded for another writer's larger one. NEXT
 * stays NEXT, and of two needs the smaller holds. */

/* Asyncio thread, a send that found sc->tx full: FULL over no arm, else
 * NEXT. */
static inline void aiopquic_stream_ctx_tx_drain_arm_full(
        aiopquic_stream_ctx_t* sc) {
    uint32_t cur = atomic_load_explicit(&sc->tx_drain_pending,
                                        memory_order_relaxed);
    while (!atomic_compare_exchange_weak_explicit(
               &sc->tx_drain_pending, &cur,
               cur == 0 ? AIOPQUIC_TX_DRAIN_FULL : AIOPQUIC_TX_DRAIN_NEXT,
               memory_order_acq_rel, memory_order_relaxed)) {
    }
}

/* A need as stored: capped at the ring's capacity, so an empty ring
 * always meets it; a need of a byte or two is NEXT. */
static inline uint32_t aiopquic_stream_ctx_tx_need_value(
        const aiopquic_stream_ctx_t* sc, uint32_t need) {
    uint32_t v = need < sc->tx->capacity ? need : sc->tx->capacity;
    return v <= AIOPQUIC_TX_DRAIN_FULL ? AIOPQUIC_TX_DRAIN_NEXT : v;
}

/* Asyncio thread, right after this writer's send found sc->tx full and
 * armed FULL: replace that FULL with the write's need. Nothing else can
 * have stored FULL since (asyncio runs nothing in between; the worker
 * never stores it), and no recheck is needed: a pull before this took
 * the FULL and fires, and an arm already there stays. Not a new arm. */
static inline int aiopquic_stream_ctx_tx_drain_size_full(
        aiopquic_stream_ctx_t* sc, uint32_t need) {
    if (!sc || !sc->tx) return 0;
    uint32_t full = AIOPQUIC_TX_DRAIN_FULL;
    return atomic_compare_exchange_strong_explicit(
        &sc->tx_drain_pending, &full,
        aiopquic_stream_ctx_tx_need_value(sc, need),
        memory_order_acq_rel, memory_order_relaxed);
}

/* Asyncio thread, a parked writer re-arming after a wake that freed too
 * little: wake once `need` bytes are free. A read-modify-write like every
 * arm, so the caller's recheck of sc->tx after it sees any pull whose
 * take missed the arm. Counted as an arm only over no arm. */
static inline void aiopquic_stream_ctx_tx_drain_need(
        aiopquic_stream_ctx_t* sc, uint32_t need) {
    if (!sc || !sc->tx) return;
    uint32_t v = aiopquic_stream_ctx_tx_need_value(sc, need);
    uint32_t cur = atomic_load_explicit(&sc->tx_drain_pending,
                                        memory_order_relaxed);
    uint32_t next;
    do {
        next = cur == 0 ? v
             : cur <= AIOPQUIC_TX_DRAIN_FULL ? AIOPQUIC_TX_DRAIN_NEXT
             : cur < v ? cur : v;
    } while (!atomic_compare_exchange_weak_explicit(
                 &sc->tx_drain_pending, &cur, next,
                 memory_order_acq_rel, memory_order_relaxed));
    if (cur == 0) {
        sc->cnt_drain_arms++;
        sc->last_drain_arm_ns = aiopquic_now_ns();
    }
}

/* Worker, after pulling from sc->tx: takes the drain arm and returns it,
 * 0 if none. An exchange, so a writer's arm is ordered against the pull.
 * A nonzero value goes to aiopquic_stream_ctx_tx_drain_due. */
static inline uint32_t aiopquic_stream_ctx_tx_drain_take(
        aiopquic_stream_ctx_t* sc) {
    return atomic_exchange_explicit(&sc->tx_drain_pending, 0,
                                    memory_order_acq_rel);
}

/* Worker: put a taken need back by the rules above. Returns 1 when it
 * went back as it was, 0 when an arm stored since kept or took its place. */
static inline int aiopquic_stream_ctx_tx_drain_rearm(
        aiopquic_stream_ctx_t* sc, uint32_t armed) {
    uint32_t cur = 0;
    for (;;) {
        uint32_t next = cur == 0 ? armed
                      : cur <= AIOPQUIC_TX_DRAIN_FULL ? AIOPQUIC_TX_DRAIN_NEXT
                      : cur < armed ? cur : armed;
        if (next == cur) return 0;
        if (atomic_compare_exchange_weak_explicit(
                &sc->tx_drain_pending, &cur, next,
                memory_order_acq_rel, memory_order_relaxed)) {
            return next == armed && cur == 0;
        }
    }
}

/* Worker: whether a taken arm is due. A need is due once the ring has
 * that many bytes free, or when the stream ends or a pending reset holds
 * its tail back. */
static inline int aiopquic_stream_ctx_tx_drain_ready(
        const aiopquic_stream_ctx_t* sc, aiopquic_stream_buf_t* sb,
        uint32_t armed) {
    return armed <= AIOPQUIC_TX_DRAIN_FULL
        || aiopquic_stream_buf_free(sb) >= armed
        || sc->tx_reset_pending
        || aiopquic_stream_buf_fin_pending(sb);
}

/* Worker, with an arm just taken: 1 when the wake is due (the caller
 * emits STREAM_TX_DRAINED), else the arm is put back. */
static inline int aiopquic_stream_ctx_tx_drain_due(
        aiopquic_stream_ctx_t* sc, aiopquic_stream_buf_t* sb,
        uint32_t armed) {
    if (aiopquic_stream_ctx_tx_drain_ready(sc, sb, armed)) return 1;
    (void)aiopquic_stream_ctx_tx_drain_rearm(sc, armed);
    return 0;
}

/* Producer, after committing bytes or a FIN: 1 when the stream was parked
 * and needs a MARK_ACTIVE. The fence orders the commit before the load of
 * tx_armed (pairs with aiopquic_stream_ctx_tx_park). */
static inline int aiopquic_stream_ctx_tx_arm(aiopquic_stream_ctx_t* sc) {
    atomic_thread_fence(memory_order_seq_cst);
    return atomic_exchange_explicit(&sc->tx_armed, 1,
                                    memory_order_seq_cst) == 0;
}

/* Producer, when its MARK_ACTIVE did not post: the next commit posts one. */
static inline void aiopquic_stream_ctx_tx_disarm(aiopquic_stream_ctx_t* sc) {
    atomic_store_explicit(&sc->tx_armed, 0, memory_order_seq_cst);
}

static inline int aiopquic_stream_ctx_ensure_tx(aiopquic_stream_ctx_t* sc,
                                                 uint32_t capacity) {
    if (!sc) return -1;
    if (sc->tx) return 0;
    sc->tx = aiopquic_stream_buf_create(capacity);
    return sc->tx ? 0 : -1;
}

static inline int aiopquic_stream_ctx_ensure_rx(aiopquic_stream_ctx_t* sc,
                                                 uint32_t capacity) {
    if (!sc) return -1;
    if (sc->rx) return 0;
    sc->rx = aiopquic_stream_buf_create(capacity);
    return sc->rx ? 0 : -1;
}

/* Drop one reference; free tx/rx rings and the wrapper itself only
 * when this was the LAST reference. Idempotent on NULL. Safe to
 * call from any thread (asyncio drain, picoquic worker, StreamChunk
 * __dealloc__) because the refcount manipulation is atomic and the
 * "is this the final ref" test uses the return value of
 * atomic_fetch_sub. Replacement for the old free-immediately
 * semantics; existing callers transparently get the right behavior
 * (initial-ref-only callers free immediately; multi-ref callers
 * release lazily). */
static inline void aiopquic_stream_ctx_destroy(aiopquic_stream_ctx_t* sc) {
    if (!sc) return;
    uint32_t prev = atomic_fetch_sub_explicit(&sc->refcount, 1,
                                               memory_order_acq_rel);
    if (prev != 1) {
        /* Other refs still outstanding; defer actual free until they
         * each drop in turn. */
        return;
    }
    if (sc->tx) {
        /* Bytes still queued at final free will never be pulled by
         * the worker (reset/abandon/close). Credit them to the
         * discarded sink so aggregate queued accounting can't drift
         * upward across stream teardown. */
        uint32_t remaining = aiopquic_stream_buf_used(sc->tx);
        if (remaining > 0) {
            atomic_fetch_add_explicit(
                &aiopquic_cnt_tx_data_bytes_discarded,
                (uint64_t)remaining, memory_order_relaxed);
        }
        aiopquic_stream_buf_destroy(sc->tx);
    }
    if (sc->rx) aiopquic_stream_buf_destroy(sc->rx);
    free(sc);
    atomic_fetch_add_explicit(&aiopquic_cnt_sc_destroyed, 1,
                               memory_order_relaxed);
}

/* Drop bytes queued in sc->tx that will never be sent (the stream was
 * reset) and credit them as discarded now, so the process-wide queued
 * total does not wait for the final free. Consumer side: worker only,
 * after the stream's send callback is detached. Later pushes are
 * credited by aiopquic_stream_ctx_destroy. */
static inline void aiopquic_stream_ctx_tx_abandon(aiopquic_stream_ctx_t* sc) {
    if (!sc || !sc->tx) return;
    uint64_t tail = atomic_load_explicit(&sc->tx->tail, memory_order_acquire);
    uint64_t head = atomic_load_explicit(&sc->tx->head, memory_order_relaxed);
    if (tail > head) {
        atomic_fetch_add_explicit(&aiopquic_cnt_tx_data_bytes_discarded,
                                  tail - head, memory_order_relaxed);
        atomic_store_explicit(&sc->tx->head, tail, memory_order_release);
    }
}

/* Bytes of sc->tx the worker may hand to picoquic: avail, or only those
 * below a pending reset's reliable size. Worker only. */
static inline uint32_t aiopquic_stream_ctx_tx_sendable(
        const aiopquic_stream_ctx_t* sc, uint32_t avail) {
    if (!sc->tx_reset_pending) return avail;
    uint64_t head = atomic_load_explicit(&sc->tx->head, memory_order_relaxed);
    uint64_t left = sc->tx_reliable_size > head ? sc->tx_reliable_size - head : 0;
    return left < avail ? (uint32_t)left : avail;
}

/* Worker, about to park the stream after offering to_send bytes: clears
 * tx_armed, then 1 when bytes or a FIN the offer missed have arrived and
 * the stream must stay active. A commit after the clear sees 0 and posts
 * a MARK_ACTIVE instead. */
static inline int aiopquic_stream_ctx_tx_park(aiopquic_stream_ctx_t* sc,
                                              uint32_t to_send, int fin_seen) {
    atomic_store_explicit(&sc->tx_armed, 0, memory_order_seq_cst);
    atomic_thread_fence(memory_order_seq_cst);
    int fin_now = aiopquic_stream_buf_fin_pending(sc->tx);
    uint32_t avail = aiopquic_stream_buf_used(sc->tx);
    if (aiopquic_stream_ctx_tx_sendable(sc, avail) > to_send
            || (fin_now && !fin_seen && !sc->tx_reset_pending)) {
        atomic_store_explicit(&sc->tx_armed, 1, memory_order_relaxed);
        return 1;
    }
    return 0;
}

/* Atomic accessors for cross-thread fields. Cython sees plain uint64_t
 * (no _Atomic in the .pyx cdef extern); call these from both Python and
 * C sides for proper memory ordering. */
static inline uint64_t aiopquic_stream_ctx_rx_consumed_load(
        aiopquic_stream_ctx_t* sc) {
    return atomic_load_explicit(&sc->rx_consumed, memory_order_acquire);
}

static inline void aiopquic_stream_ctx_rx_consumed_add(
        aiopquic_stream_ctx_t* sc, uint64_t delta) {
    atomic_fetch_add_explicit(&sc->rx_consumed, delta, memory_order_release);
}

static inline uint64_t aiopquic_stream_ctx_rx_credit_load(
        aiopquic_stream_ctx_t* sc) {
    return atomic_load_explicit(&sc->rx_credit_limit, memory_order_acquire);
}

static inline void aiopquic_stream_ctx_rx_credit_store(
        aiopquic_stream_ctx_t* sc, uint64_t value) {
    atomic_store_explicit(&sc->rx_credit_limit, value, memory_order_release);
}

/* Per-stream "bytes pending release" accessors. Producer is
 * StreamChunk._wrap (asyncio thread); consumer is StreamChunk.__dealloc__
 * (same thread). Worker thread reads via load() during FC handler. */
static inline void aiopquic_stream_ctx_pending_add(
        aiopquic_stream_ctx_t* sc, uint64_t n) {
    if (!sc || n == 0) return;
    atomic_fetch_add_explicit(&sc->bytes_pending_release, n,
                              memory_order_release);
}

static inline void aiopquic_stream_ctx_pending_sub(
        aiopquic_stream_ctx_t* sc, uint64_t n) {
    if (!sc || n == 0) return;
    atomic_fetch_sub_explicit(&sc->bytes_pending_release, n,
                              memory_order_release);
}

static inline uint64_t aiopquic_stream_ctx_pending_load(
        aiopquic_stream_ctx_t* sc) {
    if (!sc) return 0;
    return atomic_load_explicit(&sc->bytes_pending_release,
                                memory_order_acquire);
}

/* last_fc_push_consumed accessors. Hysteresis state for the
 * asyncio-side _push_fc_credit gate in _transport.pyx. */
static inline uint64_t aiopquic_stream_ctx_last_fc_push_consumed_load(
        aiopquic_stream_ctx_t* sc) {
    if (!sc) return 0;
    return atomic_load_explicit(&sc->last_fc_push_consumed,
                                memory_order_relaxed);
}

static inline void aiopquic_stream_ctx_last_fc_push_consumed_store(
        aiopquic_stream_ctx_t* sc, uint64_t v) {
    if (!sc) return;
    atomic_store_explicit(&sc->last_fc_push_consumed, v,
                          memory_order_relaxed);
}

/* rx_event_pending arm/clear. Arm returns 1 iff this caller set it and
 * must push the notification event; 0 means one is already in flight.
 * The drain side clears BEFORE it pops sc->rx, so an arrival after the
 * clear re-arms (worst case one empty notification). Both are exchanges:
 * with a store or a failed CAS, each side's ring access could pass its
 * flag access and the bytes would sit unnotified. */
static inline int aiopquic_stream_ctx_rx_event_pending_arm(
        aiopquic_stream_ctx_t* sc) {
    return atomic_exchange_explicit(&sc->rx_event_pending, 1,
                                    memory_order_acq_rel) == 0;
}

static inline void aiopquic_stream_ctx_rx_event_pending_clear(
        aiopquic_stream_ctx_t* sc) {
    (void)atomic_exchange_explicit(&sc->rx_event_pending, 0,
                                   memory_order_acq_rel);
}

/* Combined send-data fast path. Atomic from Python's perspective:
 * lazy-allocates the TX ring on first call, atomically pushes `data`
 * (all-or-nothing — never commits a partial accept), optionally sets
 * FIN. Pull model unchanged: bytes go into the SPSC TX ring; picoquic
 * still pulls at wire rate via prepare_to_send.
 *
 * Returns:
 *    1  pushed all `len` bytes (and set FIN if requested);
 *    0  no bytes pushed because ring full (caller must retry);
 *   -1  allocation / NULL-arg failure (caller raises).
 *
 * The all-or-nothing guarantee is the reason this exists as one C
 * call rather than the Python-level ensure/free/push triple: with
 * Python control between free-check and push, a writer thread cannot
 * race the underlying ring (single-producer model already guarantees
 * that), but ALSO the partial-accept window of stream_buf_push gets
 * eliminated — `len > free_bytes` is detected and rejected before
 * any tail advance happens, so a caller catching "not all pushed"
 * can safely retry the entire `data` buffer.
 */
static inline int aiopquic_stream_ctx_send_data(
        aiopquic_stream_ctx_t* sc,
        const uint8_t* data, uint32_t len,
        uint32_t capacity, uint8_t set_fin) {
    if (!sc) return -1;
    if (!sc->tx) {
        sc->tx = aiopquic_stream_buf_create(capacity);
        if (!sc->tx) return -1;
    }
    if (len > sc->tx->capacity) return -2;  /* can never fit */
    if (len > 0) {
        /* All-or-nothing: pre-check free_bytes against full request,
         * then call push only when the whole request fits. push is
         * single-producer so there is no concurrent writer to consume
         * the room between the check and the push. */
        uint64_t tail = atomic_load_explicit(&sc->tx->tail,
                                             memory_order_relaxed);
        uint64_t head = atomic_load_explicit(&sc->tx->head,
                                             memory_order_acquire);
        uint32_t free_bytes = sc->tx->capacity - (uint32_t)(tail - head);
        if (free_bytes < len) {
            /* Arm the edge-trigger so the worker emits one
             * SPSC_EVT_STREAM_TX_DRAINED when it next drains bytes
             * from sc->tx, then re-check: a drain that finished before
             * the arm took nothing and may not run again. */
            sc->cnt_drain_arms++;
            sc->last_drain_arm_ns = aiopquic_now_ns();
            aiopquic_stream_ctx_tx_drain_arm_full(sc);
            head = atomic_load_explicit(&sc->tx->head, memory_order_acquire);
            free_bytes = sc->tx->capacity - (uint32_t)(tail - head);
            if (free_bytes < len) return 0;
            /* Room after all: push. The arm stays (another waiter may
             * own it); the worst case is one spurious wake. */
        }
        uint32_t accepted = aiopquic_stream_buf_push(sc->tx, data, len);
        if (accepted != len) return 0;  /* defensive; shouldn't happen */
    }
    if (set_fin) {
        aiopquic_stream_buf_set_fin(sc->tx);
    }
    return 1;
}
