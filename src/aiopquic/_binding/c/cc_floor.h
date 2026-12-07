/*
 * cc_floor.h — "bbr1-floor", "bbr-floor" and "c4-floor": picoquic's bbr1,
 * bbr (v3) or c4 with a media-rate floor, and the process-wide
 * congestion-control table that registers them.
 *
 * Every callback delegates to the inner algorithm on its own state. After
 * each notify, while the floor is engaged, pacing is raised to at least the
 * floor rate whatever the inner algorithm's phase (drain and probe-down
 * included), and cwin to at least that rate times (smoothed RTT + the
 * outage span), never under twice its BDP, so loss does not cut a live
 * stream below its own rate and a short outage does not stop the sender.
 *
 * Media rate: bytes acked per 1 s bin, a bin counting when at least 3/4 of
 * its acked bytes were app-limited, so a backlog drained at full rate does
 * not inflate it much. The estimate is the largest counted bin of the last
 * 10 s, held while no bin counts (the sender is below demand).
 *
 * Floor rate: media x (1 + headroom), headroom = loss / (1 - loss) + 5%
 * (at most 100%), loss being the lost share of the last 10 s; K<ratio>
 * fixes the ratio instead. See aiopquic_cc_floor_rate() for the cap.
 *
 * The floor releases (plain inner algorithm) while the windowed min RTT
 * has grown past baseline + max(baseline / 4, 10 ms), baseline being the
 * lowest windowed min RTT since the floor first engaged, until growth is
 * back under half that; or while more than half the bytes of the last
 * 1-2 RTTs were lost. With a latency budget L, queueing delay up to
 * L - 2 x baseline still arrives in time, so the guard allows that much
 * growth.
 *
 * Outage ride-through: when in-flight data has had no ack for more than a
 * PTO but at most the outage span, and the floor was engaged at the last
 * ack, the loss guard holds off and losses declared meanwhile are not
 * counted, so the floor keeps pacing and cwin up and the sender keeps
 * sending at the floor rate. The same holds for 2 smoothed RTTs after acks
 * resume, while the outage's losses are declared. Span: O<ms> if given,
 * else the latency budget L (data sent within L of the outage start can
 * still arrive in time, and the queue guard already allows that much
 * queueing), else 4 x the baseline min RTT. A longer outage releases the
 * floor through the loss guard as before.
 *
 * Options: K<ratio> fixes the ratio; R<bits/s> pins the media rate;
 * L<ms> is the latency budget; O<ms> is the outage span, O0 turning the
 * ride-through off. Other characters are ignored, and reach the inner
 * algorithm with these four removed: bbr reads R and L as its own
 * experiment switches.
 *
 * Network thread only: state is per path and picoquic calls a connection's
 * controller from its context's one thread.
 *
 * Copyright (c) 2026, aiopquic contributors. BSD-3-Clause license.
 */

#ifndef AIOPQUIC_CC_FLOOR_H
#define AIOPQUIC_CC_FLOOR_H

#include <stdint.h>
#include <stdlib.h>
#include <picoquic.h>
#include "picoquic_internal.h"
#include "picoquic_newreno.h"
#include "picoquic_cubic.h"
#include "picoquic_bbr.h"
#include "picoquic_bbr1.h"
#include "picoquic_fastcc.h"
#include "picoquic_prague.h"
#include "c4.h"

#define AIOPQUIC_CC_BBR1_FLOOR_ID "bbr1-floor"
#define AIOPQUIC_CC_BBR_FLOOR_ID "bbr-floor"
#define AIOPQUIC_CC_C4_FLOOR_ID "c4-floor"
#define AIOPQUIC_CC_ALGO_NUMBER_BBR1_FLOOR 64
#define AIOPQUIC_CC_ALGO_NUMBER_BBR_FLOOR 65
#define AIOPQUIC_CC_ALGO_NUMBER_C4_FLOOR 66
#define AIOPQUIC_CC_FLOOR_K_MAX 16.0
#define AIOPQUIC_CC_FLOOR_R_MAX 1000000000000ull  /* bits/s */
#define AIOPQUIC_CC_FLOOR_MARGIN 0.05
#define AIOPQUIC_CC_FLOOR_HEADROOM_MAX 1.0
#define AIOPQUIC_CC_FLOOR_LOSS_MAX 0.5
#define AIOPQUIC_CC_FLOOR_RATE_WIN_MIN_US 25000ull
#define AIOPQUIC_CC_FLOOR_LOSS_MIN_BYTES 16384ull
#define AIOPQUIC_CC_FLOOR_BIN_US 1000000ull
#define AIOPQUIC_CC_FLOOR_WINDOW_US 10000000ull
#define AIOPQUIC_CC_FLOOR_NB_BINS 16
#define AIOPQUIC_CC_FLOOR_RTT_WIN_US 500000ull
#define AIOPQUIC_CC_FLOOR_GROWTH_DIV 4
#define AIOPQUIC_CC_FLOOR_GROWTH_MIN_US 10000ull
#define AIOPQUIC_CC_FLOOR_L_MAX_MS 600000ull
#define AIOPQUIC_CC_FLOOR_SPAN_UNSET UINT64_MAX
#define AIOPQUIC_CC_FLOOR_SPAN_RTTS 4
#define AIOPQUIC_CC_FLOOR_RECOVER_RTTS 2

/* cc_state bits above the inner algorithm's state byte. */
#define AIOPQUIC_CC_FLOOR_ENGAGED 0x100u
#define AIOPQUIC_CC_FLOOR_QUEUE_GUARD 0x200u
#define AIOPQUIC_CC_FLOOR_LOSS_GUARD 0x400u
#define AIOPQUIC_CC_FLOOR_RIDE 0x800u

typedef struct {
    uint64_t end;                   /* 0 = empty */
    uint64_t media;                 /* bytes/s; 0 = bin not app-limited */
    uint64_t bw_max;                /* bytes/s */
    uint64_t lost;
    uint64_t delivered;
} aiopquic_cc_floor_bin_t;

typedef struct {
    picoquic_congestion_algorithm_t const* inner;
    void* inner_state;
    char inner_options[256];        /* the inner algorithm keeps a pointer */
    double k;                       /* 0 = headroom from loss */
    uint64_t pinned_rate;           /* bytes/s; 0 = estimate */
    uint64_t budget_us;             /* latency budget; 0 = none */
    uint64_t span_opt_us;           /* outage span; SPAN_UNSET = derived, 0 = off */
    uint64_t estimate;              /* bytes/s */
    uint64_t floor_rate;            /* bytes/s */

    uint64_t bin_start;
    uint64_t bin_bytes;
    uint64_t bin_app_bytes;
    uint64_t bin_bw_max;
    uint64_t rate_win_start;
    uint64_t rate_win_mark;
    uint64_t bin_lost_mark;
    uint64_t bin_delivered_mark;
    aiopquic_cc_floor_bin_t bins[AIOPQUIC_CC_FLOOR_NB_BINS];
    unsigned int bin_next;
    double loss;
    double loss_min;
    uint64_t bw_max;

    uint64_t rtt_win_start;
    uint64_t rtt_min_cur;
    uint64_t rtt_min_prev;
    uint64_t rtt_base;              /* 0 = not engaged yet */

    uint64_t loss_win_start;
    uint64_t lost_mark;
    uint64_t delivered_mark;
    uint64_t lost_prev;
    uint64_t delivered_prev;

    uint64_t last_ack;              /* 0 = none yet */
    uint64_t recover_until;

    unsigned int bin_started : 1;
    unsigned int queue_guard : 1;
    unsigned int loss_guard : 1;
    unsigned int engaged : 1;
    unsigned int ack_engaged : 1;   /* engaged as of the last ack */
    unsigned int riding : 1;
} aiopquic_cc_floor_t;

/* Digits at *x, saturating past max; *x moves past them. Returns the
 * digit count. */
static int aiopquic_cc_floor_parse_uint(const char** x, uint64_t max, uint64_t* out) {
    uint64_t u = 0;
    int digits = 0;
    while (**x >= '0' && **x <= '9') {
        if (u <= max) {
            u = u * 10 + (uint64_t)(**x - '0');
        }
        digits++;
        (*x)++;
    }
    *out = u;
    return digits;
}

/* K<ratio> (0 < K <= 16), R<bits/s> (up to 1 Tb/s), L<ms> (1 ms to
 * 10 min) and O<ms> (0 to 10 min); each output keeps its value when absent
 * or out of range. */
static void aiopquic_cc_floor_parse_options(const char* x, double* k,
                                            uint64_t* rate_bps,
                                            uint64_t* budget_ms,
                                            uint64_t* span_ms) {
    if (x == NULL) {
        return;
    }
    while (*x != 0) {
        char c = *x++;
        if (c == 'K') {
            double d = 0.0;
            double div = 1.0;
            int dotted = 0;
            int digits = 0;
            while (*x != 0) {
                if (*x >= '0' && *x <= '9') {
                    if (dotted) {
                        div /= 10.0;
                        d += div * (*x - '0');
                    } else if (d < 1e6) {
                        d = d * 10.0 + (*x - '0');
                    }
                    digits++;
                } else if (*x == '.' && !dotted) {
                    dotted = 1;
                } else {
                    break;
                }
                x++;
            }
            if (digits > 0 && d > 0.0 && d <= AIOPQUIC_CC_FLOOR_K_MAX) {
                *k = d;
            }
        } else if (c == 'R') {
            uint64_t u;
            if (aiopquic_cc_floor_parse_uint(&x, AIOPQUIC_CC_FLOOR_R_MAX, &u) > 0
                && u <= AIOPQUIC_CC_FLOOR_R_MAX) {
                *rate_bps = u;
            }
        } else if (c == 'L') {
            uint64_t u;
            if (aiopquic_cc_floor_parse_uint(&x, AIOPQUIC_CC_FLOOR_L_MAX_MS, &u) > 0
                && u > 0 && u <= AIOPQUIC_CC_FLOOR_L_MAX_MS) {
                *budget_ms = u;
            }
        } else if (c == 'O') {
            uint64_t u;
            if (aiopquic_cc_floor_parse_uint(&x, AIOPQUIC_CC_FLOOR_L_MAX_MS, &u) > 0
                && u <= AIOPQUIC_CC_FLOOR_L_MAX_MS) {
                *span_ms = u;
            }
        }
    }
}

/* option_string without the floor's K, R, L and O fields, for the inner
 * algorithm; out holds at most n - 1 characters. */
static void aiopquic_cc_floor_inner_options(const char* x, char* out, size_t n) {
    size_t i = 0;
    if (n == 0) {
        return;
    }
    while (x != NULL && *x != 0) {
        char c = *x++;
        if (c == 'K' || c == 'R' || c == 'L' || c == 'O') {
            while ((*x >= '0' && *x <= '9') || (c == 'K' && *x == '.')) {
                x++;
            }
            continue;
        }
        if (i + 1 < n) {
            out[i++] = c;
        }
    }
    out[i] = 0;
}

/* Floor rate in bytes/s. Above the media rate it is capped at the
 * bottleneck estimate: the 10 s max delivery rate over (1 - the 10 s min
 * per-second loss, the path's non-congestive loss). No margin below it:
 * under random loss the samples are the floor's own rate, so a margin would
 * ratchet the floor down. The cap never takes the floor below the media
 * rate (K x media rate for K < 1). */
static uint64_t aiopquic_cc_floor_rate(uint64_t media, double k, double loss,
                                       double loss_min, uint64_t bw_max) {
    if (media == 0) {
        return 0;
    }
    double ratio = k;
    if (ratio <= 0.0) {
        double l = loss < AIOPQUIC_CC_FLOOR_LOSS_MAX ? loss : AIOPQUIC_CC_FLOOR_LOSS_MAX;
        double h = (l > 0.0 ? l / (1.0 - l) : 0.0) + AIOPQUIC_CC_FLOOR_MARGIN;
        ratio = 1.0 + (h < AIOPQUIC_CC_FLOOR_HEADROOM_MAX ? h : AIOPQUIC_CC_FLOOR_HEADROOM_MAX);
    }
    double rate = ratio * (double)media;
    double low = ratio < 1.0 ? rate : (double)media;
    double lm = loss_min > 0.0 ? loss_min : 0.0;
    if (lm > AIOPQUIC_CC_FLOOR_LOSS_MAX) {
        lm = AIOPQUIC_CC_FLOOR_LOSS_MAX;
    }
    double cap = (double)bw_max / (1.0 - lm);
    if (rate > cap) {
        rate = cap > low ? cap : low;
    }
    return (uint64_t)rate;
}

/* Queue guard with hysteresis: set past base + max(base / 4, 10 ms,
 * budget - 2 x base) of windowed min RTT, cleared at or under half that
 * growth. */
static int aiopquic_cc_floor_queue_guard(int held, uint64_t base, uint64_t wmin,
                                         uint64_t budget) {
    if (base == 0 || wmin == UINT64_MAX) {
        return held;
    }
    uint64_t limit = base / AIOPQUIC_CC_FLOOR_GROWTH_DIV;
    if (limit < AIOPQUIC_CC_FLOOR_GROWTH_MIN_US) {
        limit = AIOPQUIC_CC_FLOOR_GROWTH_MIN_US;
    }
    if (budget > 2 * base && budget - 2 * base > limit) {
        limit = budget - 2 * base;
    }
    uint64_t growth = wmin > base ? wmin - base : 0;
    return held ? growth > limit / 2 : growth > limit;
}

/* A bin's media rate in bytes/s, 0 when under 3/4 of its acked bytes were
 * app-limited. All its acked bytes count: the sender kept up with demand
 * for most of the bin, and counting only the app-limited ones would put
 * the estimate up to 1/4 under the media rate. */
static uint64_t aiopquic_cc_floor_bin_media(uint64_t bytes, uint64_t app_bytes,
                                            uint64_t duration_us) {
    if (bytes == 0 || duration_us == 0 || 4 * app_bytes < 3 * bytes) {
        return 0;
    }
    return (uint64_t)((double)bytes * 1000000.0 / (double)duration_us);
}

/* Outage span in microseconds: O if set, else the latency budget, else
 * 4 x min RTT. */
static uint64_t aiopquic_cc_floor_span(uint64_t span_opt, uint64_t budget,
                                       uint64_t rtt_min) {
    if (span_opt != AIOPQUIC_CC_FLOOR_SPAN_UNSET) {
        return span_opt;
    }
    if (budget > 0) {
        return budget;
    }
    return AIOPQUIC_CC_FLOOR_SPAN_RTTS * rtt_min;
}

/* Floor cwin in bytes: room to send at rate for srtt + span without an
 * ack, at least 2 x the BDP. */
static uint64_t aiopquic_cc_floor_cwin(double rate, uint64_t srtt, uint64_t span) {
    uint64_t extra = span > srtt ? span : srtt;
    return (uint64_t)(rate * (double)(srtt + extra) / 1000000.0);
}

/* Pacing (bytes/s) and cwin after the inner algorithm set them, with the
 * floor engaged: raised to the floor's, never lowered. */
static void aiopquic_cc_floor_hold(uint64_t pacing, uint64_t cwin, double rate,
                                   uint64_t srtt, uint64_t span,
                                   double* pacing_out, uint64_t* cwin_out) {
    double p = (double)pacing;
    *pacing_out = p < rate ? rate : p;
    uint64_t c = aiopquic_cc_floor_cwin(rate, srtt, span);
    *cwin_out = cwin < c ? c : cwin;
}

/* Whether losses are outage losses: before recover_until, or with the
 * floor engaged at the last ack, no feedback for more than pto and at most
 * span. since: the later of the last ack and the oldest unacked
 * ack-eliciting packet's send time, so an app-limited pause is no gap. */
static int aiopquic_cc_floor_ride(int ack_engaged, uint64_t since, uint64_t now,
                                  uint64_t pto, uint64_t span,
                                  uint64_t recover_until) {
    if (now < recover_until) {
        return 1;
    }
    if (!ack_engaged || since == 0 || span == 0 || now < since) {
        return 0;
    }
    uint64_t gap = now - since;
    return gap > pto && gap <= span;
}

/* bbr1's send quantum for that pacing rate (default quantum ratio). */
static inline uint64_t aiopquic_cc_floor_quantum(double rate, size_t mtu) {
    if (rate < 150000.0) {
        return (uint64_t)mtu;
    }
    if (rate < 3000000.0) {
        return 2ull * mtu;
    }
    uint64_t q = (uint64_t)(rate * 0.001);
    return q > 0x10000 ? 0x10000 : q;
}

static void aiopquic_cc_floor_reset_guards(aiopquic_cc_floor_t* f,
                                           picoquic_path_t* path_x,
                                           uint64_t now) {
    f->rtt_win_start = now;
    f->rtt_min_cur = UINT64_MAX;
    f->rtt_min_prev = UINT64_MAX;
    f->rtt_base = 0;
    f->loss_win_start = now;
    f->lost_mark = path_x->total_bytes_lost;
    f->delivered_mark = path_x->delivered;
    f->lost_prev = 0;
    f->delivered_prev = 0;
    f->queue_guard = 0;
    f->loss_guard = 0;
    f->recover_until = 0;
    f->riding = 0;
}

/* Refreshes the windowed loss, min loss and max delivery rate, the current
 * bin's delivery rate included. */
static void aiopquic_cc_floor_window(aiopquic_cc_floor_t* f, uint64_t now) {
    uint64_t lost = 0;
    uint64_t total = 0;
    double loss_min = -1.0;
    uint64_t bw = f->bin_bw_max;
    for (unsigned int i = 0; i < AIOPQUIC_CC_FLOOR_NB_BINS; i++) {
        aiopquic_cc_floor_bin_t* b = &f->bins[i];
        if (b->end == 0 || b->end + AIOPQUIC_CC_FLOOR_WINDOW_US <= now) {
            continue;
        }
        uint64_t t = b->lost + b->delivered;
        lost += b->lost;
        total += t;
        if (t >= AIOPQUIC_CC_FLOOR_LOSS_MIN_BYTES) {
            double l = (double)b->lost / (double)t;
            if (loss_min < 0.0 || l < loss_min) {
                loss_min = l;
            }
        }
        if (b->bw_max > bw) {
            bw = b->bw_max;
        }
    }
    f->loss = total > 0 ? (double)lost / (double)total : 0.0;
    f->loss_min = loss_min > 0.0 ? loss_min : 0.0;
    f->bw_max = bw;
}

static void aiopquic_cc_floor_close_bin(aiopquic_cc_floor_t* f, picoquic_path_t* path_x,
                                        uint64_t now) {
    /* Spurious-loss corrections can lower total_bytes_lost. */
    if (path_x->total_bytes_lost < f->bin_lost_mark) {
        f->bin_lost_mark = path_x->total_bytes_lost;
    }
    aiopquic_cc_floor_bin_t* b = &f->bins[f->bin_next];
    b->end = now;
    b->media = aiopquic_cc_floor_bin_media(f->bin_bytes, f->bin_app_bytes,
                                           now - f->bin_start);
    b->bw_max = f->bin_bw_max;
    b->lost = path_x->total_bytes_lost - f->bin_lost_mark;
    b->delivered = path_x->delivered - f->bin_delivered_mark;
    f->bin_next = (f->bin_next + 1) % AIOPQUIC_CC_FLOOR_NB_BINS;

    if (f->pinned_rate == 0) {
        uint64_t best = 0;
        int found = 0;
        for (unsigned int i = 0; i < AIOPQUIC_CC_FLOOR_NB_BINS; i++) {
            aiopquic_cc_floor_bin_t* c = &f->bins[i];
            if (c->end != 0 && c->media != 0 && c->end + AIOPQUIC_CC_FLOOR_WINDOW_US > now) {
                found = 1;
                if (c->media > best) {
                    best = c->media;
                }
            }
        }
        if (found) {
            f->estimate = best;
        }
    }
    f->bin_start = now;
    f->bin_bytes = 0;
    f->bin_app_bytes = 0;
    f->bin_bw_max = 0;
    f->bin_lost_mark = path_x->total_bytes_lost;
    f->bin_delivered_mark = path_x->delivered;
}

static uint64_t aiopquic_cc_floor_path_span(aiopquic_cc_floor_t* f, picoquic_path_t* path_x) {
    return aiopquic_cc_floor_span(f->span_opt_us, f->budget_us,
                                  f->rtt_base != 0 ? f->rtt_base : path_x->rtt_min);
}

/* aiopquic_cc_floor_ride() for this path now. */
static int aiopquic_cc_floor_riding(aiopquic_cc_floor_t* f, picoquic_path_t* path_x,
                                    uint64_t now, uint64_t recover_until) {
    uint64_t since = f->last_ack;
    picoquic_cnx_t* cnx = path_x->cnx;
    if (since != 0 && cnx != NULL) {
        picoquic_packet_context_t* pkt_ctx = cnx->is_multipath_enabled
            ? &path_x->pkt_ctx : &cnx->pkt_ctx[picoquic_packet_context_application];
        picoquic_packet_t* p = picoquic_first_ack_eliciting_packet(pkt_ctx);
        if (p != NULL && p->send_time > since) {
            since = p->send_time;
        }
    }
    uint64_t pto = path_x->retransmit_timer > path_x->smoothed_rtt
        ? path_x->retransmit_timer : path_x->smoothed_rtt;
    return aiopquic_cc_floor_ride(f->ack_engaged, since, now, pto,
                                  aiopquic_cc_floor_path_span(f, path_x), recover_until);
}

static void aiopquic_cc_floor_on_ack(aiopquic_cc_floor_t* f, picoquic_path_t* path_x,
                                     picoquic_per_ack_state_t* ack, uint64_t now) {
    /* First ack after a ridden outage: the outage's losses are declared next. */
    if (aiopquic_cc_floor_riding(f, path_x, now, 0)) {
        f->recover_until = now + AIOPQUIC_CC_FLOOR_RECOVER_RTTS * path_x->smoothed_rtt;
    }
    f->last_ack = now;
    if (!f->bin_started) {
        f->bin_started = 1;
        f->bin_start = now;
        f->bin_lost_mark = path_x->total_bytes_lost;
        f->bin_delivered_mark = path_x->delivered;
    } else if (now >= f->bin_start + AIOPQUIC_CC_FLOOR_BIN_US) {
        aiopquic_cc_floor_close_bin(f, path_x, now);
    }
    f->bin_bytes += ack->nb_bytes_acknowledged;
    if (ack->is_app_limited) {
        f->bin_app_bytes += ack->nb_bytes_acknowledged;
    }
    /* Delivery rate over windows of max(smoothed RTT, 25 ms). */
    uint64_t win = path_x->smoothed_rtt > AIOPQUIC_CC_FLOOR_RATE_WIN_MIN_US
        ? path_x->smoothed_rtt : AIOPQUIC_CC_FLOOR_RATE_WIN_MIN_US;
    if (f->rate_win_start == 0) {
        f->rate_win_start = now;
        f->rate_win_mark = path_x->delivered;
    } else if (now >= f->rate_win_start + win) {
        uint64_t bw = (uint64_t)((double)(path_x->delivered - f->rate_win_mark) * 1000000.0
                                 / (double)(now - f->rate_win_start));
        if (bw > f->bin_bw_max) {
            f->bin_bw_max = bw;
        }
        f->rate_win_start = now;
        f->rate_win_mark = path_x->delivered;
    }
    aiopquic_cc_floor_window(f, now);
}

static void aiopquic_cc_floor_on_rtt(aiopquic_cc_floor_t* f, uint64_t rtt,
                                     uint64_t now) {
    if (rtt == 0) {
        return;
    }
    if (now >= f->rtt_win_start + AIOPQUIC_CC_FLOOR_RTT_WIN_US) {
        f->rtt_min_prev = f->rtt_min_cur;
        f->rtt_min_cur = UINT64_MAX;
        f->rtt_win_start = now;
    }
    if (rtt < f->rtt_min_cur) {
        f->rtt_min_cur = rtt;
    }
}

static void aiopquic_cc_floor_update_guards(aiopquic_cc_floor_t* f,
                                            picoquic_path_t* path_x,
                                            uint64_t now) {
    uint64_t wmin = f->rtt_min_cur < f->rtt_min_prev ? f->rtt_min_cur : f->rtt_min_prev;
    if (f->rtt_base != 0 && wmin < f->rtt_base) {
        f->rtt_base = wmin;
    }
    f->queue_guard = aiopquic_cc_floor_queue_guard(f->queue_guard, f->rtt_base, wmin,
                                                   f->budget_us);

    f->riding = aiopquic_cc_floor_riding(f, path_x, now, f->recover_until);
    if (f->riding) {
        f->lost_mark = path_x->total_bytes_lost;
        f->delivered_mark = path_x->delivered;
        f->lost_prev = 0;
        f->delivered_prev = 0;
        f->loss_win_start = now;
        f->loss_guard = 0;
        return;
    }
    if (path_x->total_bytes_lost < f->lost_mark) {
        f->lost_mark = path_x->total_bytes_lost;
    }
    uint64_t lost = path_x->total_bytes_lost - f->lost_mark;
    uint64_t delivered = path_x->delivered - f->delivered_mark;
    uint64_t win = path_x->smoothed_rtt > 1000 ? path_x->smoothed_rtt : 1000;
    if (now >= f->loss_win_start + win) {
        f->lost_prev = lost;
        f->delivered_prev = delivered;
        f->lost_mark = path_x->total_bytes_lost;
        f->delivered_mark = path_x->delivered;
        f->loss_win_start = now;
        lost = 0;
        delivered = 0;
    }
    lost += f->lost_prev;
    delivered += f->delivered_prev;
    if (lost > 0 || delivered > 0) {
        f->loss_guard = lost > delivered;
    }
}

static void aiopquic_cc_floor_apply(aiopquic_cc_floor_t* f, picoquic_path_t* path_x,
                                    int is_ack) {
    uint64_t media = f->pinned_rate != 0 ? f->pinned_rate : f->estimate;
    f->floor_rate = aiopquic_cc_floor_rate(media, f->k, f->loss, f->loss_min, f->bw_max);
    if (media > 0 && f->rtt_base == 0) {
        uint64_t wmin = f->rtt_min_cur < f->rtt_min_prev ? f->rtt_min_cur : f->rtt_min_prev;
        if (wmin != UINT64_MAX) {
            f->rtt_base = wmin;
        }
    }
    f->engaged = media > 0 && !f->queue_guard && !f->loss_guard;
    if (is_ack) {
        f->ack_engaged = f->engaged;
    }
    if (!f->engaged) {
        return;
    }
    double rate = (double)f->floor_rate;
    double pacing;
    uint64_t cwin;
    aiopquic_cc_floor_hold(path_x->pacing.rate, path_x->cwin, rate, path_x->smoothed_rtt,
                           aiopquic_cc_floor_path_span(f, path_x), &pacing, &cwin);
    if (pacing > (double)path_x->pacing.rate) {
        picoquic_update_pacing_rate(path_x, pacing,
                                    aiopquic_cc_floor_quantum(pacing, path_x->send_mtu));
    }
    path_x->cwin = cwin;
}

static void aiopquic_cc_floor_init(picoquic_path_t* path_x, char const* option_string,
                                   uint64_t current_time,
                                   picoquic_congestion_algorithm_t const* inner) {
    aiopquic_cc_floor_t* f = (aiopquic_cc_floor_t*)calloc(1, sizeof(*f));
    path_x->congestion_alg_state = NULL;
    if (f == NULL) {
        return;
    }
    aiopquic_cc_floor_inner_options(option_string, f->inner_options, sizeof(f->inner_options));
    inner->alg_init(path_x, f->inner_options, current_time);
    if (path_x->congestion_alg_state == NULL) {
        free(f);
        return;
    }
    f->inner = inner;
    f->inner_state = path_x->congestion_alg_state;
    uint64_t rate_bps = 0;
    uint64_t budget_ms = 0;
    uint64_t span_ms = AIOPQUIC_CC_FLOOR_SPAN_UNSET;
    aiopquic_cc_floor_parse_options(option_string, &f->k, &rate_bps, &budget_ms, &span_ms);
    f->pinned_rate = rate_bps / 8;
    f->budget_us = budget_ms * 1000;
    f->span_opt_us = span_ms == AIOPQUIC_CC_FLOOR_SPAN_UNSET
        ? AIOPQUIC_CC_FLOOR_SPAN_UNSET : span_ms * 1000;
    aiopquic_cc_floor_reset_guards(f, path_x, current_time);
    path_x->congestion_alg_state = f;
}

static void aiopquic_cc_bbr1_floor_init(picoquic_path_t* path_x, char const* option_string,
                                        uint64_t current_time) {
    aiopquic_cc_floor_init(path_x, option_string, current_time, picoquic_bbr1_algorithm);
}

static void aiopquic_cc_bbr_floor_init(picoquic_path_t* path_x, char const* option_string,
                                       uint64_t current_time) {
    aiopquic_cc_floor_init(path_x, option_string, current_time, picoquic_bbr_algorithm);
}

static void aiopquic_cc_c4_floor_init(picoquic_path_t* path_x, char const* option_string,
                                      uint64_t current_time) {
    aiopquic_cc_floor_init(path_x, option_string, current_time, c4_algorithm);
}

static void aiopquic_cc_floor_notify(picoquic_cnx_t* cnx, picoquic_path_t* path_x,
                                     picoquic_congestion_notification_t notification,
                                     picoquic_per_ack_state_t* ack_state,
                                     uint64_t current_time) {
    aiopquic_cc_floor_t* f = (aiopquic_cc_floor_t*)path_x->congestion_alg_state;
    if (f == NULL) {
        return;
    }
    path_x->congestion_alg_state = f->inner_state;
    f->inner->alg_notify(cnx, path_x, notification, ack_state, current_time);
    f->inner_state = path_x->congestion_alg_state;
    path_x->congestion_alg_state = f;

    switch (notification) {
    case picoquic_congestion_notification_acknowledgement:
        if (ack_state != NULL) {
            aiopquic_cc_floor_on_ack(f, path_x, ack_state, current_time);
            aiopquic_cc_floor_on_rtt(f, ack_state->rtt_measurement, current_time);
        }
        break;
    case picoquic_congestion_notification_rtt_measurement:
        if (ack_state != NULL) {
            aiopquic_cc_floor_on_rtt(f, ack_state->rtt_measurement, current_time);
        }
        break;
    case picoquic_congestion_notification_reset:
        aiopquic_cc_floor_reset_guards(f, path_x, current_time);
        break;
    default:
        break;
    }
    aiopquic_cc_floor_update_guards(f, path_x, current_time);
    aiopquic_cc_floor_apply(f, path_x,
                            notification == picoquic_congestion_notification_acknowledgement
                            && ack_state != NULL);
}

static void aiopquic_cc_floor_delete(picoquic_path_t* path_x) {
    aiopquic_cc_floor_t* f = (aiopquic_cc_floor_t*)path_x->congestion_alg_state;
    if (f != NULL) {
        path_x->congestion_alg_state = f->inner_state;
        f->inner->alg_delete(path_x);
        free(f);
    }
    path_x->congestion_alg_state = NULL;
}

static inline uint64_t aiopquic_cc_floor_sat32(uint64_t v) {
    return v > 0xffffffffull ? 0xffffffffull : v;
}

/* cc_state: the inner algorithm's state (bits 0-7), ENGAGED / QUEUE_GUARD
 * / LOSS_GUARD / RIDE (bits 8-11), the media rate in bytes/s (bits 32-63).
 * cc_param: the inner algorithm's bandwidth (bits 0-31) and the floor rate
 * (bits 32-63), bytes/s. Rates saturate at 2^32 - 1. */
static void aiopquic_cc_floor_observe(picoquic_path_t* path_x, uint64_t* cc_state,
                                      uint64_t* cc_param) {
    aiopquic_cc_floor_t* f = (aiopquic_cc_floor_t*)path_x->congestion_alg_state;
    *cc_state = 0;
    *cc_param = 0;
    if (f == NULL || f->inner_state == NULL) {
        return;
    }
    uint64_t s = 0;
    uint64_t p = 0;
    path_x->congestion_alg_state = f->inner_state;
    f->inner->alg_observe(path_x, &s, &p);
    path_x->congestion_alg_state = f;

    uint64_t media = f->pinned_rate != 0 ? f->pinned_rate : f->estimate;
    uint64_t flags = (f->engaged ? AIOPQUIC_CC_FLOOR_ENGAGED : 0)
        | (f->queue_guard ? AIOPQUIC_CC_FLOOR_QUEUE_GUARD : 0)
        | (f->loss_guard ? AIOPQUIC_CC_FLOOR_LOSS_GUARD : 0)
        | (f->riding ? AIOPQUIC_CC_FLOOR_RIDE : 0);
    *cc_state = (s & 0xff) | flags | (aiopquic_cc_floor_sat32(media) << 32);
    *cc_param = aiopquic_cc_floor_sat32(p)
        | (aiopquic_cc_floor_sat32(f->floor_rate) << 32);
}

static picoquic_congestion_algorithm_t aiopquic_cc_bbr1_floor_algorithm_struct = {
    AIOPQUIC_CC_BBR1_FLOOR_ID, AIOPQUIC_CC_ALGO_NUMBER_BBR1_FLOOR, PICOQUIC_ECN_ECT_0,
    aiopquic_cc_bbr1_floor_init,
    aiopquic_cc_floor_notify,
    aiopquic_cc_floor_delete,
    aiopquic_cc_floor_observe
};

static picoquic_congestion_algorithm_t aiopquic_cc_bbr_floor_algorithm_struct = {
    AIOPQUIC_CC_BBR_FLOOR_ID, AIOPQUIC_CC_ALGO_NUMBER_BBR_FLOOR, PICOQUIC_ECN_ECT_0,
    aiopquic_cc_bbr_floor_init,
    aiopquic_cc_floor_notify,
    aiopquic_cc_floor_delete,
    aiopquic_cc_floor_observe
};

static picoquic_congestion_algorithm_t aiopquic_cc_c4_floor_algorithm_struct = {
    AIOPQUIC_CC_C4_FLOOR_ID, AIOPQUIC_CC_ALGO_NUMBER_C4_FLOOR, PICOQUIC_ECN_ECT_1,
    aiopquic_cc_c4_floor_init,
    aiopquic_cc_floor_notify,
    aiopquic_cc_floor_delete,
    aiopquic_cc_floor_observe
};

/* picoquic keeps a pointer to this table: it must outlive every context. */
static picoquic_congestion_algorithm_t const* aiopquic_cc_algorithms[11];

/* picoquic's eight algorithms plus the three floor ones. Call once per
 * process, before any network thread starts: those threads read the table. */
static void aiopquic_register_cc_algorithms(void) {
    size_t n = 0;
    aiopquic_cc_algorithms[n++] = picoquic_newreno_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_cubic_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_dcubic_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_fastcc_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_bbr_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_prague_algorithm;
    aiopquic_cc_algorithms[n++] = picoquic_bbr1_algorithm;
    aiopquic_cc_algorithms[n++] = c4_algorithm;
    aiopquic_cc_algorithms[n++] = &aiopquic_cc_bbr1_floor_algorithm_struct;
    aiopquic_cc_algorithms[n++] = &aiopquic_cc_bbr_floor_algorithm_struct;
    aiopquic_cc_algorithms[n++] = &aiopquic_cc_c4_floor_algorithm_struct;
    picoquic_register_congestion_control_algorithms(aiopquic_cc_algorithms, n);
}

#endif /* AIOPQUIC_CC_FLOOR_H */
