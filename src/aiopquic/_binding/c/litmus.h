/*
 * Lost-wake litmus harness (test only).
 *
 * Each round puts one wake protocol in the state just before a race,
 * runs the two sides on two threads with a random skew, and checks the
 * outcome: a side that will wait must be woken, or work must not be left
 * where neither side will look. Returns the number of lost wakes.
 */
#ifndef AIOPQUIC_LITMUS_H
#define AIOPQUIC_LITMUS_H

#include "callback.h"
#include <pthread.h>
#include <sched.h>

enum {
    AIOPQUIC_LITMUS_RX_NOTIFY = 0,   /* notify_rx vs clear_rx */
    AIOPQUIC_LITMUS_TX_WAKE = 1,     /* tx_wake_needed vs worker idle arm */
    AIOPQUIC_LITMUS_RX_EVENT = 2,    /* rx_event_pending arm vs clear */
    AIOPQUIC_LITMUS_TX_DRAIN = 3,    /* send_data arm vs worker take */
    AIOPQUIC_LITMUS_TX_RING = 4,     /* TX event ring arm vs worker drain */
    AIOPQUIC_LITMUS_DGRAM = 5,       /* datagram push arm vs worker take */
    AIOPQUIC_LITMUS_RX_DRAINED = 6,  /* late notify_rx for a drained entry vs clear_rx */
    AIOPQUIC_LITMUS_TX_NEED = 7,     /* full send + need arm vs worker pulls */
    AIOPQUIC_LITMUS_TX_REFILL = 8,   /* need re-arm + recheck vs worker pulls */
    AIOPQUIC_LITMUS_TX_MIXED = 9,    /* NEXT arm over a parked need vs put-back */
    AIOPQUIC_LITMUS_TX_TWO = 10,     /* a second writer's full send over a parked need */
};

/* Write size of the need rounds; the worker frees it in two pulls of
 * half. */
#define AIOPQUIC_LITMUS_NEED 16u

/* Outcomes the need rounds count, so a run shows it reached each side of
 * every race and not only that no wake was lost. */
enum {
    AIOPQUIC_LITMUS_C_TAKE_NONE = 0,  /* a take found no arm */
    AIOPQUIC_LITMUS_C_TAKE_NEXT,
    AIOPQUIC_LITMUS_C_TAKE_FULL,
    AIOPQUIC_LITMUS_C_TAKE_NEED,
    AIOPQUIC_LITMUS_C_REARM_WON,      /* a need went back as it was */
    AIOPQUIC_LITMUS_C_REARM_LOST,     /* an arm stored meanwhile kept or took its place */
    AIOPQUIC_LITMUS_C_SAW_PULL,       /* the producer saw the room and does not wait */
    AIOPQUIC_LITMUS_C_WAITS,          /* the producer waits */
    AIOPQUIC_LITMUS_C_SIZE_WON,       /* the need replaced its send's FULL */
    AIOPQUIC_LITMUS_C_SIZE_LOST,      /* a take had that FULL first */
    AIOPQUIC_LITMUS_CLASSES
};

typedef struct {
    _Atomic(uint32_t) count;
    _Atomic(uint32_t) gen;
} aiopquic_litmus_barrier_t;

static inline void aiopquic_litmus_barrier_wait(aiopquic_litmus_barrier_t* b) {
    uint32_t g = atomic_load(&b->gen);
    if (atomic_fetch_add(&b->count, 1) == 1) {
        atomic_store(&b->count, 0);
        atomic_fetch_add(&b->gen, 1);
        return;
    }
    uint32_t spins = 0;
    while (atomic_load(&b->gen) == g) {
        if (++spins > 4096) { sched_yield(); spins = 0; }
    }
}

typedef struct {
    int kind;
    uint64_t rounds;
    aiopquic_litmus_barrier_t bar;
    aiopquic_ctx_t* ctx;
    aiopquic_stream_ctx_t* sc;
    aiopquic_dgram_buf_t* db;
    int waits;      /* producer will wait for a wake */
    int woke;       /* producer posted a wake itself */
    uint64_t lost;
    uint32_t pseed, cseed;      /* skew seeds inside a side's race */
    uint64_t round;
    uint32_t pcls, ccls;        /* outcome bits of the round, per side */
    uint64_t classes[AIOPQUIC_LITMUS_CLASSES];
} aiopquic_litmus_t;

static inline uint32_t aiopquic_litmus_rand(uint32_t* s) {
    uint32_t x = *s;
    x ^= x << 13; x ^= x >> 17; x ^= x << 5;
    *s = x;
    return x;
}

static inline void aiopquic_litmus_skew(uint32_t* s) {
    uint32_t n = aiopquic_litmus_rand(s) & 63;
    for (volatile uint32_t i = 0; i < n; i++) { }
}

static inline int aiopquic_litmus_fd_readable(aiopquic_ctx_t* ctx) {
    int got = 0;
#ifdef __linux__
    uint64_t v;
    if (read(ctx->eventfd, &v, sizeof(v)) > 0) got = 1;
#else
    uint8_t buf[64];
    while (read(ctx->eventfd, buf, sizeof(buf)) > 0) got = 1;
#endif
    return got;
}

static inline void aiopquic_litmus_ring_clear(spsc_ring_t* r) {
    while (spsc_ring_peek(r) != NULL) spsc_ring_pop(r);
}

static inline void aiopquic_litmus_tx_ring_fill(aiopquic_ctx_t* ctx) {
    spsc_entry_t e = {0};
    e.event_type = SPSC_EVT_TX_SET_STREAM_PRIORITY;
    while (spsc_ring_push(ctx->tx_event_ring, &e, NULL, 0) == 0) { }
}

static inline void aiopquic_litmus_dgram_fill(aiopquic_dgram_buf_t* db) {
    uint8_t rec[8] = {0};
    while (aiopquic_dgram_buf_used(db) + AIOPQUIC_DGRAM_REC_HDR + sizeof(rec)
           <= db->capacity) {
        (void)aiopquic_dgram_buf_push_record(db, rec, sizeof(rec));
    }
}

/* Consumer thread, between rounds: reset to the pre-race state. */
static inline void aiopquic_litmus_setup(aiopquic_litmus_t* L) {
    aiopquic_ctx_t* ctx = L->ctx;
    L->waits = 0;
    L->woke = 0;
    switch (L->kind) {
    case AIOPQUIC_LITMUS_RX_NOTIFY:
        aiopquic_litmus_ring_clear(ctx->rx_event_ring);
        (void)aiopquic_litmus_fd_readable(ctx);
        __atomic_store_n(&ctx->rx_notify_pending, 1, __ATOMIC_SEQ_CST);
        break;
    case AIOPQUIC_LITMUS_TX_WAKE:
        /* The worker is running and about to wait. */
        aiopquic_litmus_ring_clear(ctx->tx_event_ring);
        __atomic_store_n(&ctx->tx_worker_idle, 0, __ATOMIC_SEQ_CST);
        break;
    case AIOPQUIC_LITMUS_RX_EVENT: {
        uint32_t used = aiopquic_stream_buf_used(L->sc->rx);
        uint8_t tmp[64];
        while (used > 0) {
            uint32_t k = used < sizeof(tmp) ? used : (uint32_t)sizeof(tmp);
            used -= aiopquic_stream_buf_pop(L->sc->rx, tmp, k);
        }
        atomic_store(&L->sc->rx_event_pending, 1);
        break;
    }
    case AIOPQUIC_LITMUS_TX_DRAIN:
    case AIOPQUIC_LITMUS_TX_NEED:
    case AIOPQUIC_LITMUS_TX_REFILL:
    case AIOPQUIC_LITMUS_TX_MIXED:
    case AIOPQUIC_LITMUS_TX_TWO: {
        uint8_t fill[64] = {0};
        uint8_t tmp[64];
        uint32_t left = aiopquic_stream_buf_used(L->sc->tx);
        while (left > 0) {
            uint32_t k = left < sizeof(tmp) ? left : (uint32_t)sizeof(tmp);
            left -= aiopquic_stream_buf_pop(L->sc->tx, tmp, k);
        }
        while (aiopquic_stream_buf_free(L->sc->tx) > 0) {
            uint32_t f = aiopquic_stream_buf_free(L->sc->tx);
            (void)aiopquic_stream_buf_push(L->sc->tx, fill,
                                           f < sizeof(fill) ? f : (uint32_t)sizeof(fill));
        }
        /* TX_MIXED, TX_TWO: a writer is parked with its need armed;
         * every other TX_REFILL round, one whose need is larger. */
        uint32_t parked = 0;
        if (L->kind == AIOPQUIC_LITMUS_TX_MIXED
                || L->kind == AIOPQUIC_LITMUS_TX_TWO) {
            parked = AIOPQUIC_LITMUS_NEED;
        } else if (L->kind == AIOPQUIC_LITMUS_TX_REFILL && (L->round & 1)) {
            parked = 2 * AIOPQUIC_LITMUS_NEED;
        }
        atomic_store(&L->sc->tx_drain_pending, parked);
        L->round++;
        break;
    }
    case AIOPQUIC_LITMUS_TX_RING:
        aiopquic_litmus_ring_clear(ctx->rx_event_ring);
        (void)aiopquic_litmus_fd_readable(ctx);
        aiopquic_litmus_tx_ring_fill(ctx);
        __atomic_store_n(&ctx->tx_event_ring_drain_pending, 0, __ATOMIC_SEQ_CST);
        __atomic_store_n(&ctx->rx_notify_pending, 0, __ATOMIC_SEQ_CST);
        break;
    case AIOPQUIC_LITMUS_DGRAM:
        aiopquic_litmus_dgram_fill(L->db);
        atomic_store(&L->db->drain_pending, 0);
        break;
    case AIOPQUIC_LITMUS_RX_DRAINED: {
        /* An earlier notify flipped pending and wrote the wake fd. */
        aiopquic_litmus_ring_clear(ctx->rx_event_ring);
        (void)aiopquic_litmus_fd_readable(ctx);
        __atomic_store_n(&ctx->rx_notify_pending, 1, __ATOMIC_SEQ_CST);
#ifdef __linux__
        uint64_t one = 1;
        (void)!write(ctx->wake_write_fd, &one, sizeof(one));
#else
        uint8_t b = 1;
        (void)!write(ctx->wake_write_fd, &b, 1);
#endif
        break;
    }
    }
}

/* Producer side of the race. */
static inline void aiopquic_litmus_produce(aiopquic_litmus_t* L) {
    aiopquic_ctx_t* ctx = L->ctx;
    spsc_entry_t e = {0};
    switch (L->kind) {
    case AIOPQUIC_LITMUS_RX_NOTIFY:
        e.event_type = SPSC_EVT_READY;
        (void)aiopquic_rx_push(ctx, &e, NULL, 0);
        break;
    case AIOPQUIC_LITMUS_TX_WAKE:
        e.event_type = SPSC_EVT_TX_SET_STREAM_PRIORITY;
        (void)spsc_ring_push(ctx->tx_event_ring, &e, NULL, 0);
        L->woke = aiopquic_tx_wake_needed(ctx);
        break;
    case AIOPQUIC_LITMUS_RX_EVENT: {
        uint8_t b[8] = {0};
        (void)aiopquic_stream_buf_push(L->sc->rx, b, sizeof(b));
        L->woke = aiopquic_stream_ctx_rx_event_pending_arm(L->sc);
        break;
    }
    case AIOPQUIC_LITMUS_TX_DRAIN: {
        uint8_t b[16] = {0};
        L->waits = aiopquic_stream_ctx_send_data(
            L->sc, b, sizeof(b), L->sc->tx->capacity, 0) == 0;
        break;
    }
    case AIOPQUIC_LITMUS_TX_NEED: {
        /* send_stream_data_drained's first park: the full send arms FULL,
         * the need replaces that FULL, then it waits without a recheck. */
        uint8_t b[AIOPQUIC_LITMUS_NEED] = {0};
        if (aiopquic_stream_ctx_send_data(
                L->sc, b, sizeof(b), L->sc->tx->capacity, 0) == 0) {
            aiopquic_litmus_skew(&L->pseed);
            L->pcls |= 1u << (aiopquic_stream_ctx_tx_drain_size_full(
                                  L->sc, sizeof(b))
                              ? AIOPQUIC_LITMUS_C_SIZE_WON
                              : AIOPQUIC_LITMUS_C_SIZE_LOST);
            L->waits = 1;
        }
        L->pcls |= 1u << (L->waits ? AIOPQUIC_LITMUS_C_WAITS
                                   : AIOPQUIC_LITMUS_C_SAW_PULL);
        break;
    }
    case AIOPQUIC_LITMUS_TX_REFILL:
        /* Its re-arm after a wake that freed too little. */
        aiopquic_stream_ctx_tx_drain_need(L->sc, AIOPQUIC_LITMUS_NEED);
        L->waits = aiopquic_stream_buf_free(L->sc->tx) < AIOPQUIC_LITMUS_NEED;
        L->pcls |= 1u << (L->waits ? AIOPQUIC_LITMUS_C_WAITS
                                   : AIOPQUIC_LITMUS_C_SAW_PULL);
        break;
    case AIOPQUIC_LITMUS_TX_TWO: {
        /* A second writer's whole-ring write: its full send, then its
         * need in place of that send's FULL. */
        uint8_t b[64] = {0};
        uint32_t cap = L->sc->tx->capacity;
        if (aiopquic_stream_ctx_send_data(L->sc, b, cap, cap, 0) == 0) {
            aiopquic_litmus_skew(&L->pseed);
            L->pcls |= 1u << (aiopquic_stream_ctx_tx_drain_size_full(L->sc, cap)
                              ? AIOPQUIC_LITMUS_C_SIZE_WON
                              : AIOPQUIC_LITMUS_C_SIZE_LOST);
            L->waits = 1;
        }
        L->pcls |= 1u << (L->waits ? AIOPQUIC_LITMUS_C_WAITS
                                   : AIOPQUIC_LITMUS_C_SAW_PULL);
        break;
    }
    case AIOPQUIC_LITMUS_TX_MIXED:
        /* A byte budget's next-drain arm over the parked need. */
        aiopquic_set_tx_data_drain_pending(L->sc);
        L->waits = aiopquic_stream_buf_free(L->sc->tx) < AIOPQUIC_LITMUS_NEED;
        L->pcls |= 1u << (L->waits ? AIOPQUIC_LITMUS_C_WAITS
                                   : AIOPQUIC_LITMUS_C_SAW_PULL);
        break;
    case AIOPQUIC_LITMUS_TX_RING:
        /* The TransportContext.send_stream_data pre-check. */
        if (spsc_ring_count(ctx->tx_event_ring) >= ctx->tx_event_ring->capacity) {
            L->waits = aiopquic_arm_tx_event_ring_drain_pending(ctx);
        }
        break;
    case AIOPQUIC_LITMUS_DGRAM: {
        uint8_t b[8] = {0};
        L->waits = aiopquic_dgram_buf_push_record(L->db, b, sizeof(b)) == 0;
        break;
    }
    case AIOPQUIC_LITMUS_RX_DRAINED: {
        /* Push and notify are separate steps: the consumer can drain the
         * entry before its notify runs. The delay spans clear_rx. */
        static uint32_t seed = 0x6a09e667u;
        e.event_type = SPSC_EVT_READY;
        (void)spsc_ring_push(ctx->rx_event_ring, &e, NULL, 0);
        uint32_t n = aiopquic_litmus_rand(&seed) & 2047;
        for (volatile uint32_t i = 0; i < n; i++) { }
        aiopquic_notify_rx(ctx);
        break;
    }
    }
}

/* Consumer side of the race; returns 1 on a lost wake. */
static inline int aiopquic_litmus_consume(aiopquic_litmus_t* L) {
    aiopquic_ctx_t* ctx = L->ctx;
    switch (L->kind) {
    case AIOPQUIC_LITMUS_RX_NOTIFY:
        aiopquic_clear_rx(ctx);
        return 0;
    case AIOPQUIC_LITMUS_TX_WAKE: {
        int saw = aiopquic_tx_worker_idle_arm(ctx);
        return 0x10 | saw;
    }
    case AIOPQUIC_LITMUS_RX_EVENT: {
        aiopquic_stream_ctx_rx_event_pending_clear(L->sc);
        int saw = aiopquic_stream_buf_used(L->sc->rx) > 0;
        return 0x10 | saw;
    }
    case AIOPQUIC_LITMUS_TX_DRAIN: {
        uint8_t tmp[64];
        uint32_t used = aiopquic_stream_buf_used(L->sc->tx);
        while (used > 0) {
            uint32_t k = used < sizeof(tmp) ? used : (uint32_t)sizeof(tmp);
            used -= aiopquic_stream_buf_pop(L->sc->tx, tmp, k);
        }
        uint32_t armed = aiopquic_stream_ctx_tx_drain_take(L->sc);
        return 0x20 | (armed != 0
                       && aiopquic_stream_ctx_tx_drain_due(L->sc, L->sc->tx, armed));
    }
    case AIOPQUIC_LITMUS_TX_NEED:
    case AIOPQUIC_LITMUS_TX_REFILL:
    case AIOPQUIC_LITMUS_TX_MIXED:
    case AIOPQUIC_LITMUS_TX_TWO: {
        /* Two pulls, each followed by the worker's take and, for a need
         * not due, its put-back (aiopquic_stream_ctx_tx_drain_due, with a
         * skew before the put-back): only the second frees the need. */
        uint8_t tmp[AIOPQUIC_LITMUS_NEED / 2];
        int fired = 0;
        for (int i = 0; i < 2; i++) {
            aiopquic_stream_buf_pop(L->sc->tx, tmp, sizeof(tmp));
            uint32_t armed = aiopquic_stream_ctx_tx_drain_take(L->sc);
            L->ccls |= 1u << (armed == 0 ? AIOPQUIC_LITMUS_C_TAKE_NONE
                            : armed == AIOPQUIC_TX_DRAIN_NEXT ? AIOPQUIC_LITMUS_C_TAKE_NEXT
                            : armed == AIOPQUIC_TX_DRAIN_FULL ? AIOPQUIC_LITMUS_C_TAKE_FULL
                            : AIOPQUIC_LITMUS_C_TAKE_NEED);
            if (armed == 0) continue;
            if (aiopquic_stream_ctx_tx_drain_ready(L->sc, L->sc->tx, armed)) {
                fired = 1;
                continue;
            }
            aiopquic_litmus_skew(&L->cseed);
            L->ccls |= 1u << (aiopquic_stream_ctx_tx_drain_rearm(L->sc, armed)
                              ? AIOPQUIC_LITMUS_C_REARM_WON
                              : AIOPQUIC_LITMUS_C_REARM_LOST);
        }
        return 0x20 | fired;
    }
    case AIOPQUIC_LITMUS_TX_RING:
        while (spsc_ring_peek(ctx->tx_event_ring) != NULL) {
            spsc_ring_pop(ctx->tx_event_ring);
            aiopquic_maybe_fire_tx_event_ring_drained(ctx);
        }
        aiopquic_tx_event_ring_drained_final(ctx);
        return 0;
    case AIOPQUIC_LITMUS_DGRAM: {
        uint8_t tmp[64];
        uint32_t len;
        while ((len = aiopquic_dgram_buf_peek_len(L->db)) > 0) {
            aiopquic_dgram_buf_pop_into(L->db, tmp, len);
        }
        return 0x20 | aiopquic_dgram_buf_drain_take(L->db);
    }
    case AIOPQUIC_LITMUS_RX_DRAINED:
        while (spsc_ring_peek(ctx->rx_event_ring) == NULL) { }
        spsc_ring_pop(ctx->rx_event_ring);
        aiopquic_clear_rx(ctx);
        return 0;
    }
    return 0;
}

/* After both sides finished: 1 if a wake was lost. */
static inline int aiopquic_litmus_check(aiopquic_litmus_t* L, int c) {
    aiopquic_ctx_t* ctx = L->ctx;
    switch (L->kind) {
    case AIOPQUIC_LITMUS_RX_NOTIFY: {
        int pending = !spsc_ring_empty(ctx->rx_event_ring);
        return pending && !aiopquic_litmus_fd_readable(ctx);
    }
    case AIOPQUIC_LITMUS_TX_WAKE:
    case AIOPQUIC_LITMUS_RX_EVENT:
        return !L->woke && !(c & 1);
    case AIOPQUIC_LITMUS_TX_DRAIN:
    case AIOPQUIC_LITMUS_TX_NEED:
    case AIOPQUIC_LITMUS_TX_REFILL:
    case AIOPQUIC_LITMUS_DGRAM:
        return L->waits && !(c & 1);
    case AIOPQUIC_LITMUS_TX_TWO:
        /* The second pull frees the parked writer's need: the second
         * writer's larger one must not have taken its place. */
        return !(c & 1);
    case AIOPQUIC_LITMUS_TX_MIXED:
        /* The second pull frees the need, so the parked writer is lost
         * too when nothing fired and nothing stays armed. */
        return !(c & 1) && (L->waits
            || atomic_load(&L->sc->tx_drain_pending) == 0);
    case AIOPQUIC_LITMUS_RX_DRAINED: {
        /* pending=1 with no wake to read: every later push skips its write. */
        int pending = __atomic_load_n(&ctx->rx_notify_pending, __ATOMIC_SEQ_CST);
        return pending && !aiopquic_litmus_fd_readable(ctx);
    }
    case AIOPQUIC_LITMUS_TX_RING: {
        int fired = 0;
        spsc_entry_t* e;
        while ((e = spsc_ring_peek(ctx->rx_event_ring)) != NULL) {
            if (e->event_type == SPSC_EVT_TX_EVENT_RING_DRAINED) fired = 1;
            spsc_ring_pop(ctx->rx_event_ring);
        }
        return L->waits && !fired;
    }
    }
    return 0;
}

static void* aiopquic_litmus_producer(void* arg) {
    aiopquic_litmus_t* L = (aiopquic_litmus_t*)arg;
    uint32_t seed = 0x9e3779b9u;
    for (uint64_t i = 0; i < L->rounds; i++) {
        aiopquic_litmus_barrier_wait(&L->bar);   /* state ready */
        aiopquic_litmus_skew(&seed);
        aiopquic_litmus_produce(L);
        aiopquic_litmus_barrier_wait(&L->bar);   /* both done */
    }
    return NULL;
}

/* Runs `rounds` rounds of `kind`; returns lost wakes, or -1 on setup
 * failure, and adds each outcome's count of rounds to classes (NULL for
 * none). Blocks the caller until both threads finish. */
static inline int64_t aiopquic_litmus_run(int kind, uint64_t rounds,
                                          uint64_t* classes) {
    aiopquic_litmus_t L;
    memset(&L, 0, sizeof(L));
    L.kind = kind;
    L.rounds = rounds;
    L.pseed = 0x85ebca6bu;
    L.cseed = 0xc2b2ae35u;
    L.ctx = aiopquic_ctx_create(16, 64, 50);
    L.sc = aiopquic_stream_ctx_create();
    L.db = aiopquic_dgram_buf_create(64, 8);
    if (!L.ctx || !L.sc || !L.db
            || aiopquic_stream_ctx_ensure_tx(L.sc, 64) != 0
            || aiopquic_stream_ctx_ensure_rx(L.sc, 64) != 0) {
        aiopquic_ctx_destroy(L.ctx);
        aiopquic_stream_ctx_destroy(L.sc);
        if (L.db) aiopquic_dgram_buf_unref(L.db);
        return -1;
    }
    /* No worker runs: rx_push wakes go to the eventfd only. */
    L.ctx->thread_ctx = NULL;
    pthread_t th;
    aiopquic_litmus_setup(&L);
    if (pthread_create(&th, NULL, aiopquic_litmus_producer, &L) != 0) {
        aiopquic_ctx_destroy(L.ctx);
        aiopquic_stream_ctx_destroy(L.sc);
        aiopquic_dgram_buf_unref(L.db);
        return -1;
    }
    uint32_t seed = 0x2545f491u;
    for (uint64_t i = 0; i < rounds; i++) {
        aiopquic_litmus_barrier_wait(&L.bar);
        aiopquic_litmus_skew(&seed);
        int c = aiopquic_litmus_consume(&L);
        aiopquic_litmus_barrier_wait(&L.bar);
        L.lost += (uint64_t)aiopquic_litmus_check(&L, c);
        for (int k = 0; k < AIOPQUIC_LITMUS_CLASSES; k++) {
            if ((L.pcls | L.ccls) & (1u << k)) L.classes[k]++;
        }
        L.pcls = L.ccls = 0;
        aiopquic_litmus_setup(&L);
    }
    pthread_join(th, NULL);
    if (classes != NULL) {
        for (int k = 0; k < AIOPQUIC_LITMUS_CLASSES; k++) {
            classes[k] += L.classes[k];
        }
    }
    int64_t lost = (int64_t)L.lost;
    aiopquic_ctx_destroy(L.ctx);
    aiopquic_stream_ctx_destroy(L.sc);
    aiopquic_dgram_buf_unref(L.db);
    return lost;
}

/* Pulled-bytes slots: writer threads add to their own contexts' slots,
 * `shared` of them on the shared slot, and a churn thread creates,
 * pulls on and destroys contexts, while this thread sums. Counts sums
 * that went back or ran past the bytes to be added; *end_diff is the
 * final sum less the first less every byte added, *sums the sums taken
 * while writers ran. -1 on setup failure. */
#define AIOPQUIC_PULL_LITMUS_MAXW 8

typedef struct {
    aiopquic_ctx_t* ctx;      /* NULL: the churn thread */
    uint64_t adds;
    uint32_t seed;
    _Atomic(int)* go;
    _Atomic(int) done;
} aiopquic_pull_writer_t;

static inline uint32_t aiopquic_pull_step(uint32_t* seed) {
    *seed ^= *seed << 13;
    *seed ^= *seed >> 17;
    *seed ^= *seed << 5;
    return 1 + *seed % 1500;
}

static inline uint64_t aiopquic_pull_writer_total(uint64_t adds, uint32_t seed) {
    uint64_t total = 0;
    for (uint64_t i = 0; i < adds; i++) total += aiopquic_pull_step(&seed);
    return total;
}

static void* aiopquic_pull_writer(void* arg) {
    aiopquic_pull_writer_t* w = (aiopquic_pull_writer_t*)arg;
    uint32_t seed = w->seed;
    while (!atomic_load(w->go)) {}
    if (w->ctx != NULL) {
        for (uint64_t i = 0; i < w->adds; i++) {
            aiopquic_ctx_pulled(w->ctx, aiopquic_pull_step(&seed));
        }
    } else {
        for (uint64_t i = 0; i < w->adds; i += 64) {
            aiopquic_ctx_t* c = aiopquic_ctx_create(16, 64, 50);
            if (c == NULL) break;
            for (uint64_t k = i; k < i + 64 && k < w->adds; k++) {
                aiopquic_ctx_pulled(c, aiopquic_pull_step(&seed));
            }
            aiopquic_ctx_destroy(c);
        }
    }
    atomic_store(&w->done, 1);
    return NULL;
}

static inline int64_t aiopquic_tx_pulled_litmus(uint32_t owned, uint32_t shared,
                                                uint64_t adds, int64_t* end_diff,
                                                uint64_t* sums) {
    uint32_t nw = owned + shared;
    if (nw + 1 > AIOPQUIC_PULL_LITMUS_MAXW) return -1;
    aiopquic_pull_writer_t W[AIOPQUIC_PULL_LITMUS_MAXW];
    pthread_t th[AIOPQUIC_PULL_LITMUS_MAXW];
    uint32_t fill[AIOPQUIC_TX_PULL_SLOTS];
    uint32_t nfill = 0;
    _Atomic(int) go = 0;
    memset(W, 0, sizeof(W));
    for (uint32_t i = 0; i < owned; i++) {
        W[i].ctx = aiopquic_ctx_create(16, 64, 50);
    }
    /* Fill the table so the next contexts land on the shared slot. */
    for (;;) {
        uint32_t s = aiopquic_tx_pull_slot_claim();
        if (s == AIOPQUIC_TX_PULL_SHARED) break;
        fill[nfill++] = s;
    }
    for (uint32_t i = owned; i < nw; i++) {
        W[i].ctx = aiopquic_ctx_create(16, 64, 50);
    }
    for (uint32_t i = 0; i < nfill; i++) aiopquic_tx_pull_slot_release(fill[i]);
    uint64_t expect = 0;
    int ok = 1;
    for (uint32_t i = 0; i <= nw; i++) {
        if (i < nw && W[i].ctx == NULL) ok = 0;
        W[i].adds = adds;
        W[i].seed = 0x9e3779b9u + 7919u * i;
        W[i].go = &go;
        expect += aiopquic_pull_writer_total(adds, W[i].seed);
    }
    uint32_t started = 0;
    for (; ok && started <= nw; started++) {
        if (pthread_create(&th[started], NULL, aiopquic_pull_writer,
                           &W[started]) != 0) {
            ok = 0;
            break;
        }
    }
    uint64_t first = aiopquic_tx_data_bytes_pulled_load();
    uint64_t prev = first;
    int64_t bad = 0;
    atomic_store(&go, 1);
    for (;;) {
        int all = 1;
        for (uint32_t i = 0; i < started; i++) all &= atomic_load(&W[i].done);
        uint64_t sum = aiopquic_tx_data_bytes_pulled_load();
        if (sum < prev || sum > first + expect) bad++;
        prev = sum;
        if (all) break;
        (*sums)++;
    }
    for (uint32_t i = 0; i < started; i++) pthread_join(th[i], NULL);
    *end_diff = (int64_t)(aiopquic_tx_data_bytes_pulled_load() - first - expect);
    for (uint32_t i = 0; i < nw; i++) aiopquic_ctx_destroy(W[i].ctx);
    return ok ? bad : -1;
}

#endif /* AIOPQUIC_LITMUS_H */
