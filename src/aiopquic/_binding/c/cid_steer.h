/*
 * Connection IDs that name the worker that issued them.
 *
 * Workers sharing a port issue IDs whose keyed hash is their number, and the
 * port's socket filter (asyncio/_workers.py) computes the same hash. Without
 * the key an ID looks random, so it links nothing (RFC 9000, 5.1).
 */
#ifndef AIOPQUIC_CID_STEER_H
#define AIOPQUIC_CID_STEER_H

#include <stdint.h>
#include <picoquic.h>
#include "tls_api.h"

#define AIOPQUIC_CID_STEER_BYTES 8

typedef struct st_aiopquic_cid_steer_t {
    uint32_t key[3]; /* key[1] and key[2] are odd */
    uint32_t workers;
    uint32_t worker;
} aiopquic_cid_steer_t;

static inline uint32_t aiopquic_cid_load32(const uint8_t* p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
        ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static inline uint32_t aiopquic_cid_worker(const aiopquic_cid_steer_t* steer,
    const uint8_t* id) {
    uint32_t h = (aiopquic_cid_load32(id) ^ steer->key[0]) * steer->key[1];
    h = (aiopquic_cid_load32(id + 4) ^ h) * steer->key[2];
    return (h ^ (h >> 16)) % steer->workers;
}

/* picoquic_connection_id_cb_fn: redraws picoquic's random ID until it names
 * this worker, `workers` draws on average. */
static void aiopquic_cid_steer_cb(picoquic_quic_t* quic,
    picoquic_connection_id_t cnx_id_local, picoquic_connection_id_t cnx_id_remote,
    void* cb_ctx, picoquic_connection_id_t* cnx_id_returned) {
    const aiopquic_cid_steer_t* steer = (const aiopquic_cid_steer_t*)cb_ctx;
    (void)cnx_id_local;
    (void)cnx_id_remote;
    while (cnx_id_returned->id_len >= AIOPQUIC_CID_STEER_BYTES &&
           aiopquic_cid_worker(steer, cnx_id_returned->id) != steer->worker) {
        picoquic_crypto_random(quic, cnx_id_returned->id, cnx_id_returned->id_len);
    }
}

#endif /* AIOPQUIC_CID_STEER_H */
