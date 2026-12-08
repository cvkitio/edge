/*
 * emd_mvprobe — motion vectors from libavcodec into an emd_mvgrid (see
 * emd/mvprobe.h for the threading model).
 *
 * Handoffs, all lock-free on the producer and worker side:
 *
 *   ingest --(SPSC slot ring + byte ring, sem_post)--> worker
 *   worker --(triple buffer of cell classes)---------> score_box/summary readers
 *   worker --(seqlock: episode counters)-------------> stop()
 *   worker --(atomics: counters, sway fraction)------> stats()
 *
 * Built only into libemd_mvprobe.so (dynamic libavcodec, LGPL); never into
 * the static emd binary.
 */
#include "emd/mvprobe.h"

#include <libavcodec/avcodec.h>
#include <libavutil/motion_vector.h>
#include <libavutil/opt.h>

#include <errno.h>
#include <math.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

enum { MSG_START = 1, MSG_AU, MSG_STOP };

typedef struct {
    uint32_t kind;
    uint32_t len;
    uint64_t off;     /* AU bytes at arena + off                             */
    uint64_t end;     /* byte-ring position after this message               */
    uint64_t ep;      /* MSG_START: episode id                               */
    double   t;
} msg_t;

typedef struct {
    uint32_t gw, gh;
    int      valid;   /* emd_mvgrid_classes() result for this snapshot       */
    uint8_t *cls;
    float   *eff;
} snap_t;

#define SNAP_FRESH 4u   /* flag bit next to a buffer index (0..2) */
/* Classes are recomputed for readers at most this often (stream seconds),
 * and on every 1 s tick. Walking the window's chunks costs about twice as
 * much as adding a frame; 0.2 s of staleness in a 4 s window changes
 * nothing for score_box, which the pipeline calls about once a second. */
#define PUBLISH_S 0.2
#define CTRL_SLOTS 8u   /* slots kept free for start/stop beyond queue_max */

struct emd_mvprobe {
    emd_mvcfg_t   cfg;
    emd_mvcodec_t codec;
    bool          mvs_only;

    /* --- ingest -> worker queue ---------------------------------------- */
    msg_t           *slots;
    uint32_t         nslots;
    _Atomic uint64_t q_head;      /* written by the producer               */
    _Atomic uint64_t q_tail;      /* written by the worker                 */
    uint8_t         *arena;
    uint64_t         arena_size;
    uint64_t         w_pos;       /* producer only                         */
    _Atomic uint64_t r_pos;       /* written by the worker                 */
    sem_t            sem;
    pthread_t        thread;
    bool             have_thread;
    bool             have_sem;
    _Atomic bool     quit;

    /* --- producer (ingest thread) only ---------------------------------- */
    bool     active;
    uint64_t ep_id;
    bool     ep_dropped;

    /* --- worker only ------------------------------------------------------ */
    AVCodecContext *ctx;
    AVPacket       *pkt;
    AVFrame        *frame;
    emd_mvgrid_t   *grid;
    emd_mv_t       *vecs;
    size_t          vecs_cap;
    bool            decoding;
    double          last_tick;
    double          last_pub;
    struct {
        uint64_t id;
        uint32_t frames, max_blob, max_travel, ticks;
        uint64_t sway_sum, jitter_sum;
    } ep;
    float    *wk_fwork;
    uint32_t *wk_uwork;
    uint32_t  back;               /* triple-buffer slot the worker writes   */

    /* --- worker -> readers --------------------------------------------- */
    snap_t           snaps[3];
    uint32_t         snap_cap;
    _Atomic uint32_t mid;         /* index | SNAP_FRESH                     */
    pthread_mutex_t  rd_mu;       /* among readers only; never the worker   */
    uint32_t         front;       /* under rd_mu                            */
    float           *rd_fwork;    /* under rd_mu                            */
    uint32_t        *rd_uwork;    /* under rd_mu                            */

    _Atomic uint32_t ep_seq;      /* seqlock over the ep_pub_* fields       */
    _Atomic uint64_t ep_pub_id;
    _Atomic uint32_t ep_pub_frames, ep_pub_max_blob, ep_pub_max_travel, ep_pub_ticks;
    _Atomic uint64_t ep_pub_sway, ep_pub_jitter;
    _Atomic uint32_t ep_pub_cells;

    /* Counters for stats(). Relaxed throughout: each is a standalone
     * statistic, read for display only, and orders nothing else. */
    _Atomic uint64_t decoded, dropped, mv_frames, busy_ns;
    _Atomic uint32_t sway_bits;   /* float bits of the sway fraction        */
};

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static uint32_t float_bits(float f) { uint32_t u; memcpy(&u, &f, sizeof(u)); return u; }
static float bits_float(uint32_t u) { float f; memcpy(&f, &u, sizeof(f)); return f; }

static void set_err(char *err, size_t errsz, const char *msg)
{
    if (err && errsz) snprintf(err, errsz, "%s", msg);
}

/* ---- codec support -------------------------------------------------------- */

static bool hevc_has_mvs_only(const AVCodec *dec)
{
    if (!dec || !dec->priv_class) return false;
    /* AV_OPT_SEARCH_FAKE_OBJ: search a class, given a pointer to it */
    return av_opt_find((void *)(uintptr_t)&dec->priv_class, "mvs_only", NULL, 0,
                       AV_OPT_SEARCH_FAKE_OBJ) != NULL;
}

bool emd_mvprobe_codec_supported(emd_mvcodec_t codec)
{
    if (codec == EMD_MVCODEC_H264) return avcodec_find_decoder(AV_CODEC_ID_H264) != NULL;
    /* Stock HEVC decoders export no motion vectors. The export patch and the
     * mvs_only option come together, so the option marks a patched build. */
    if (codec == EMD_MVCODEC_H265) return hevc_has_mvs_only(avcodec_find_decoder(AV_CODEC_ID_HEVC));
    return false;
}

void emd_mvprobe_libav(char *buf, size_t bufsz)
{
    if (!buf || !bufsz) return;
    unsigned v = avcodec_version();
    snprintf(buf, bufsz, "libavcodec %u.%u.%u, %s", v >> 16, (v >> 8) & 0xffu, v & 0xffu,
             avcodec_license());
}

/* ---- worker: decoder and frames ------------------------------------------ */

static int open_decoder(emd_mvprobe_t *p)
{
    const AVCodec *dec = avcodec_find_decoder(p->codec == EMD_MVCODEC_H265 ? AV_CODEC_ID_HEVC
                                                                           : AV_CODEC_ID_H264);
    if (!dec) return -1;
    p->ctx = avcodec_alloc_context3(dec);
    if (!p->ctx) return -1;
    /* One thread: a sub-stream is small, and frame threads each hold a set of
     * frame buffers. Motion vectors come from the bitstream, so the loop
     * filter can go (MV export is byte-identical without it). */
    p->ctx->thread_count     = 1;
    p->ctx->thread_type      = 0;
    p->ctx->flags2          |= AV_CODEC_FLAG2_EXPORT_MVS;
    p->ctx->skip_loop_filter = AVDISCARD_ALL;
    AVDictionary *opts = NULL;
    if (p->mvs_only) av_dict_set(&opts, "mvs_only", "1", 0);
    int r = avcodec_open2(p->ctx, dec, &opts);
    av_dict_free(&opts);
    if (r < 0) {
        avcodec_free_context(&p->ctx);
        return -1;
    }
    return 0;
}

static void publish_episode(emd_mvprobe_t *p)
{
    uint32_t s = atomic_load_explicit(&p->ep_seq, memory_order_relaxed);
    atomic_store_explicit(&p->ep_seq, s + 1, memory_order_relaxed);
    /* the odd sequence number is visible before any field changes */
    atomic_thread_fence(memory_order_release);
    atomic_store_explicit(&p->ep_pub_id, p->ep.id, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_frames, p->ep.frames, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_max_blob, p->ep.max_blob, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_max_travel, p->ep.max_travel, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_ticks, p->ep.ticks, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_sway, p->ep.sway_sum, memory_order_relaxed);
    atomic_store_explicit(&p->ep_pub_jitter, p->ep.jitter_sum, memory_order_relaxed);
    uint32_t cells = 0;
    if (p->grid) {
        uint32_t gw, gh;
        emd_mvgrid_dims(p->grid, &gw, &gh);
        cells = gw * gh;
    }
    atomic_store_explicit(&p->ep_pub_cells, cells, memory_order_relaxed);
    atomic_store_explicit(&p->ep_seq, s + 2, memory_order_release);
}

static int ensure_grid(emd_mvprobe_t *p, int width, int height)
{
    if (width <= 0 || height <= 0) return -1;
    if (p->grid && emd_mvgrid_width(p->grid) == (uint32_t)width &&
        emd_mvgrid_height(p->grid) == (uint32_t)height)
        return 0;
    emd_mvgrid_destroy(p->grid);
    p->grid = emd_mvgrid_create(&p->cfg, (uint32_t)width, (uint32_t)height);
    if (!p->grid) return -1;
    uint32_t gw, gh;
    emd_mvgrid_dims(p->grid, &gw, &gh);
    if (gw * gh > p->snap_cap) {          /* taller than 1:2 portrait */
        emd_mvgrid_destroy(p->grid);
        p->grid = NULL;
        return -1;
    }
    atomic_store_explicit(&p->sway_bits, float_bits((float)emd_mvgrid_sway_frac(p->grid)),
                          memory_order_relaxed);
    return 0;
}

static void on_frame(emd_mvprobe_t *p, const AVFrame *f, double now)
{
    atomic_fetch_add_explicit(&p->decoded, 1, memory_order_relaxed);
    if (ensure_grid(p, f->width, f->height) != 0) return;

    size_t n = 0;
    const AVFrameSideData *sd = av_frame_get_side_data(f, AV_FRAME_DATA_MOTION_VECTORS);
    if (sd) {
        atomic_fetch_add_explicit(&p->mv_frames, 1, memory_order_relaxed);
        size_t count = sd->size / sizeof(AVMotionVector);
        const AVMotionVector *mv = (const AVMotionVector *)sd->data;
        /* HEVC prediction units larger than 16x16 become 16x16 tiles
         * (emd_mv_tile): count them first */
        size_t need = 0;
        for (size_t i = 0; i < count; i++)
            if (mv[i].source < 0) need += emd_mv_tile_count(mv[i].w, mv[i].h);
        if (need > p->vecs_cap) {
            size_t cap = p->vecs_cap ? p->vecs_cap : 4096;
            while (cap < need) cap *= 2;
            emd_mv_t *v = realloc(p->vecs, cap * sizeof(*v));
            if (!v) return;
            p->vecs = v;
            p->vecs_cap = cap;
        }
        for (size_t i = 0; i < count; i++) {
            if (mv[i].source >= 0) continue;          /* keep vectors into the past */
            double s = mv[i].motion_scale > 1 ? (double)mv[i].motion_scale : 1.0;
            n += emd_mv_tile(mv[i].dst_x, mv[i].dst_y, mv[i].w, mv[i].h,
                             (float)((double)mv[i].motion_x / s),
                             (float)((double)mv[i].motion_y / s), p->vecs + n);
        }
    }
    if (emd_mvgrid_add(p->grid, now, p->vecs, n) != 0) return;
    if (p->ep.id) p->ep.frames++;

    bool tick = now - p->last_tick >= 1.0;
    if (!tick && now - p->last_pub < PUBLISH_S && now >= p->last_pub) {
        publish_episode(p);
        return;
    }
    p->last_pub = now;

    /* classes after this frame, into the back buffer */
    snap_t *b = &p->snaps[p->back];
    emd_mvclasses_t c = { .cap = p->snap_cap, .cls = b->cls, .eff = b->eff,
                          .fwork = p->wk_fwork, .uwork = p->wk_uwork };
    b->valid = emd_mvgrid_classes(p->grid, &c);
    emd_mvgrid_dims(p->grid, &b->gw, &b->gh);

    if (tick) {
        p->last_tick = now;
        if (b->valid == 1) {
            emd_mvgrid_learn(p->grid, &c);
            atomic_store_explicit(&p->sway_bits, float_bits((float)emd_mvgrid_sway_frac(p->grid)),
                                  memory_order_relaxed);
            emd_mvsummary_t s;
            emd_mvclasses_summary(&c, &s);
            if (p->ep.id) {
                p->ep.ticks++;
                if (s.travel_blob > p->ep.max_blob) p->ep.max_blob = s.travel_blob;
                if (s.travel > p->ep.max_travel) p->ep.max_travel = s.travel;
                p->ep.sway_sum += s.sway;
                p->ep.jitter_sum += s.jitter;
            }
        }
    }
    /* publish: hand the back buffer over, take the previous middle one */
    p->back = atomic_exchange_explicit(&p->mid, p->back | SNAP_FRESH, memory_order_acq_rel)
              & ~SNAP_FRESH;
    publish_episode(p);
}

static void decode_au(emd_mvprobe_t *p, const uint8_t *au, uint32_t len, double now)
{
    uint64_t t0 = now_ns();
    if (av_new_packet(p->pkt, (int)len) < 0) return;
    memcpy(p->pkt->data, au, len);
    int r = avcodec_send_packet(p->ctx, p->pkt);
    for (int tries = 0; tries < 2; tries++) {
        while (avcodec_receive_frame(p->ctx, p->frame) == 0) {
            on_frame(p, p->frame, now);
            av_frame_unref(p->frame);
        }
        if (r != AVERROR(EAGAIN)) break;
        r = avcodec_send_packet(p->ctx, p->pkt);   /* output drained: retry once */
    }
    av_packet_unref(p->pkt);
    atomic_fetch_add_explicit(&p->busy_ns, now_ns() - t0, memory_order_relaxed);
}

static void handle(emd_mvprobe_t *p, const msg_t *m, const uint8_t *data)
{
    switch (m->kind) {
    case MSG_START:
        /* One decoder per camera for the probe's life, flushed between gate
         * openings (a new context per opening leaked memory under PyAV). */
        if (p->ctx) avcodec_flush_buffers(p->ctx);
        else if (open_decoder(p) != 0) return;
        if (p->grid) emd_mvgrid_reset(p->grid);
        memset(&p->ep, 0, sizeof(p->ep));
        p->ep.id = m->ep;
        p->last_tick = m->t;
        p->last_pub = -1e300;     /* the first full window publishes at once */
        p->decoding = true;
        publish_episode(p);
        break;
    case MSG_STOP:
        p->decoding = false;
        break;
    case MSG_AU:
        if (p->ctx && p->decoding) decode_au(p, data, m->len, m->t);
        break;
    default:
        break;
    }
}

static void *worker_main(void *arg)
{
    emd_mvprobe_t *p = arg;
    for (;;) {
        while (sem_wait(&p->sem) != 0 && errno == EINTR) {}
        if (atomic_load_explicit(&p->quit, memory_order_acquire)) break;
        uint64_t tail = atomic_load_explicit(&p->q_tail, memory_order_relaxed);
        uint64_t head = atomic_load_explicit(&p->q_head, memory_order_acquire);
        while (tail != head) {
            const msg_t *m = &p->slots[tail % p->nslots];
            handle(p, m, p->arena + m->off);
            /* hand the bytes and the slot back to the producer */
            atomic_store_explicit(&p->r_pos, m->end, memory_order_release);
            atomic_store_explicit(&p->q_tail, ++tail, memory_order_release);
            if (atomic_load_explicit(&p->quit, memory_order_acquire)) return NULL;
        }
    }
    return NULL;
}

/* ---- producer --------------------------------------------------------------- */

/* 0 queued, -1 no room. */
static int push(emd_mvprobe_t *p, uint32_t kind, double t, uint64_t ep,
                const uint8_t *data, size_t len)
{
    uint64_t head = atomic_load_explicit(&p->q_head, memory_order_relaxed);  /* own */
    uint64_t tail = atomic_load_explicit(&p->q_tail, memory_order_acquire);
    uint64_t limit = kind == MSG_AU ? p->cfg.queue_max : p->nslots;
    if (head - tail >= limit) return -1;

    msg_t *m = &p->slots[head % p->nslots];
    m->kind = kind;
    m->t    = t;
    m->ep   = ep;
    m->len  = 0;
    m->off  = 0;
    if (len) {
        if (len > p->arena_size || len > UINT32_MAX) return -1;
        uint64_t rpos = atomic_load_explicit(&p->r_pos, memory_order_acquire);
        uint64_t off = p->w_pos % p->arena_size;
        uint64_t pad = off + len > p->arena_size ? p->arena_size - off : 0;
        if (p->w_pos + pad + len - rpos > p->arena_size) return -1;
        p->w_pos += pad;
        off = p->w_pos % p->arena_size;
        memcpy(p->arena + off, data, len);
        p->w_pos += len;
        m->off = off;
        m->len = (uint32_t)len;
    }
    m->end = p->w_pos;
    atomic_store_explicit(&p->q_head, head + 1, memory_order_release);
    sem_post(&p->sem);
    return 0;
}

static int submit(emd_mvprobe_t *p, uint32_t kind, double t, uint64_t ep,
                  const uint8_t *data, size_t len)
{
    if (p->cfg.sync) {
        if (len > UINT32_MAX) return -1;
        msg_t m = { .kind = kind, .len = (uint32_t)len, .ep = ep, .t = t };
        handle(p, &m, data);
        return 0;
    }
    if (push(p, kind, t, ep, data, len) == 0) return 0;
    atomic_fetch_add_explicit(&p->dropped, 1, memory_order_relaxed);
    p->ep_dropped = true;
    return -1;
}

void emd_mvprobe_start(emd_mvprobe_t *p, double now)
{
    if (p->active) return;
    p->active = true;
    p->ep_id++;
    p->ep_dropped = false;
    (void)submit(p, MSG_START, now, p->ep_id, NULL, 0);
}

int emd_mvprobe_feed(emd_mvprobe_t *p, const uint8_t *au, size_t len, double now)
{
    if (!p->active || !au || len == 0) return 1;
    return submit(p, MSG_AU, now, 0, au, len);
}

bool emd_mvprobe_stop(emd_mvprobe_t *p, double now, emd_mvepisode_t *out)
{
    if (!p->active) return false;
    p->active = false;
    (void)submit(p, MSG_STOP, now, 0, NULL, 0);

    uint64_t id;
    uint32_t frames, max_blob, max_travel, ticks, cells;
    uint64_t sway, jitter;
    for (;;) {
        uint32_t s1 = atomic_load_explicit(&p->ep_seq, memory_order_acquire);
        if (s1 & 1u) continue;                     /* the worker is mid-update */
        id         = atomic_load_explicit(&p->ep_pub_id, memory_order_relaxed);
        frames     = atomic_load_explicit(&p->ep_pub_frames, memory_order_relaxed);
        max_blob   = atomic_load_explicit(&p->ep_pub_max_blob, memory_order_relaxed);
        max_travel = atomic_load_explicit(&p->ep_pub_max_travel, memory_order_relaxed);
        ticks      = atomic_load_explicit(&p->ep_pub_ticks, memory_order_relaxed);
        sway       = atomic_load_explicit(&p->ep_pub_sway, memory_order_relaxed);
        jitter     = atomic_load_explicit(&p->ep_pub_jitter, memory_order_relaxed);
        cells      = atomic_load_explicit(&p->ep_pub_cells, memory_order_relaxed);
        /* the field loads complete before the sequence is checked again */
        atomic_thread_fence(memory_order_acquire);
        if (atomic_load_explicit(&p->ep_seq, memory_order_relaxed) == s1) break;
    }
    if (id != p->ep_id || frames == 0 || !out) return false;
    double t = ticks ? (double)ticks : 1.0;
    out->frames          = frames;
    out->max_travel_blob = max_blob;
    out->max_travel      = max_travel;
    out->ticks           = ticks;
    out->mean_sway       = (double)sway / t;
    out->mean_jitter     = (double)jitter / t;
    out->dropped         = p->ep_dropped;
    out->cells           = cells;
    return true;
}

bool emd_mvprobe_active(const emd_mvprobe_t *p) { return p->active; }

/* ---- readers ------------------------------------------------------------------ */

/* Under rd_mu: the latest snapshot. */
static snap_t *reader_snapshot(emd_mvprobe_t *p)
{
    if (atomic_load_explicit(&p->mid, memory_order_acquire) & SNAP_FRESH)
        p->front = atomic_exchange_explicit(&p->mid, p->front, memory_order_acq_rel)
                   & ~SNAP_FRESH;
    return &p->snaps[p->front];
}

int emd_mvprobe_classes(emd_mvprobe_t *p, emd_mvclasses_t *out)
{
    pthread_mutex_lock(&p->rd_mu);
    snap_t *s = reader_snapshot(p);
    int r = s->valid;
    if (r == 1) {
        uint32_t cells = s->gw * s->gh;
        if (out->cap < cells) {
            r = -1;
        } else {
            out->gw = s->gw;
            out->gh = s->gh;
            memcpy(out->cls, s->cls, cells);
            memcpy(out->eff, s->eff, cells * sizeof(float));
        }
    }
    pthread_mutex_unlock(&p->rd_mu);
    return r;
}

int emd_mvprobe_summary(emd_mvprobe_t *p, emd_mvsummary_t *out)
{
    pthread_mutex_lock(&p->rd_mu);
    snap_t *s = reader_snapshot(p);
    int r = s->valid == 1;
    if (r) {
        emd_mvclasses_t c = { .cap = p->snap_cap, .gw = s->gw, .gh = s->gh, .cls = s->cls,
                              .eff = s->eff, .fwork = p->rd_fwork, .uwork = p->rd_uwork };
        emd_mvclasses_summary(&c, out);
    }
    pthread_mutex_unlock(&p->rd_mu);
    return r;
}

int emd_mvprobe_score_box(emd_mvprobe_t *p, double x0, double y0, double x1, double y1,
                          emd_mvbox_t *out)
{
    pthread_mutex_lock(&p->rd_mu);
    snap_t *s = reader_snapshot(p);
    int r = s->valid == 1;
    if (r) {
        emd_mvclasses_t c = { .cap = p->snap_cap, .gw = s->gw, .gh = s->gh, .cls = s->cls,
                              .eff = s->eff, .fwork = p->rd_fwork, .uwork = p->rd_uwork };
        emd_mvclasses_score_box(&c, x0, y0, x1, y1, out);
    }
    pthread_mutex_unlock(&p->rd_mu);
    return r;
}

void emd_mvprobe_stats(emd_mvprobe_t *p, emd_mvstats_t *out)
{
    out->decoded   = atomic_load_explicit(&p->decoded, memory_order_relaxed);
    out->dropped   = atomic_load_explicit(&p->dropped, memory_order_relaxed);
    out->mv_frames = atomic_load_explicit(&p->mv_frames, memory_order_relaxed);
    out->busy_ns   = atomic_load_explicit(&p->busy_ns, memory_order_relaxed);
    out->queued    = atomic_load_explicit(&p->q_head, memory_order_relaxed) -
                     atomic_load_explicit(&p->q_tail, memory_order_relaxed);
    if (out->queued > p->nslots) out->queued = 0;   /* torn pair of relaxed loads */
    out->sway_frac = bits_float(atomic_load_explicit(&p->sway_bits, memory_order_relaxed));
    out->mvs_only  = p->mvs_only;
}

bool emd_mvprobe_drain(emd_mvprobe_t *p, uint32_t timeout_ms)
{
    if (p->cfg.sync) return true;
    uint64_t deadline = now_ns() + (uint64_t)timeout_ms * 1000000u;
    for (;;) {
        uint64_t head = atomic_load_explicit(&p->q_head, memory_order_acquire);
        if (atomic_load_explicit(&p->q_tail, memory_order_acquire) == head) return true;
        if (now_ns() > deadline) return false;
        struct timespec ts = { 0, 1000000 };
        nanosleep(&ts, NULL);
    }
}

/* ---- lifecycle ------------------------------------------------------------------ */

emd_mvprobe_t *emd_mvprobe_create(const emd_mvcfg_t *cfg, emd_mvcodec_t codec,
                                  char *err, size_t errsz)
{
    if (!cfg || cfg->grid_w == 0 || cfg->grid_w > 1024) {
        set_err(err, errsz, "bad configuration");
        return NULL;
    }
    if (codec != EMD_MVCODEC_H264 && codec != EMD_MVCODEC_H265) {
        set_err(err, errsz, "unknown codec");
        return NULL;
    }
    if (!emd_mvprobe_codec_supported(codec)) {
        set_err(err, errsz, codec == EMD_MVCODEC_H265
                ? "this libavcodec's HEVC decoder does not export motion vectors"
                : "libavcodec has no H.264 decoder");
        return NULL;
    }
    emd_mvprobe_t *p = calloc(1, sizeof(*p));
    if (!p) {
        set_err(err, errsz, "out of memory");
        return NULL;
    }
    p->cfg = *cfg;
    if (p->cfg.queue_max == 0) p->cfg.queue_max = 1;
    if (p->cfg.queue_bytes < 65536) p->cfg.queue_bytes = 65536;
    p->codec = codec;
    p->mvs_only = codec == EMD_MVCODEC_H265;
    p->nslots = p->cfg.queue_max + CTRL_SLOTS;
    p->arena_size = p->cfg.queue_bytes;
    p->snap_cap = cfg->grid_w * cfg->grid_w * 2;   /* up to 1:2 portrait */

    pthread_mutex_init(&p->rd_mu, NULL);
    bool ok = sem_init(&p->sem, 0, 0) == 0;
    p->have_sem = ok;
    p->pkt   = av_packet_alloc();
    p->frame = av_frame_alloc();
    if (!p->cfg.sync) {
        p->slots = calloc(p->nslots, sizeof(msg_t));
        p->arena = malloc(p->arena_size);
        ok = ok && p->slots && p->arena;
    }
    for (int i = 0; i < 3; i++) {
        p->snaps[i].cls = calloc(p->snap_cap, 1);
        p->snaps[i].eff = calloc(p->snap_cap, sizeof(float));
        ok = ok && p->snaps[i].cls && p->snaps[i].eff;
    }
    p->wk_fwork = calloc(p->snap_cap, sizeof(float));
    p->wk_uwork = calloc(p->snap_cap, sizeof(uint32_t));
    p->rd_fwork = calloc(p->snap_cap, sizeof(float));
    p->rd_uwork = calloc(p->snap_cap, sizeof(uint32_t));
    ok = ok && p->pkt && p->frame && p->wk_fwork && p->wk_uwork && p->rd_fwork && p->rd_uwork;
    p->back  = 0;
    p->front = 2;
    atomic_init(&p->mid, 1u);
    atomic_init(&p->sway_bits, float_bits(NAN));
    if (ok && !p->cfg.sync) {
        ok = pthread_create(&p->thread, NULL, worker_main, p) == 0;
        p->have_thread = ok;
    }
    if (!ok) {
        set_err(err, errsz, "out of memory");
        emd_mvprobe_destroy(p);
        return NULL;
    }
    return p;
}

void emd_mvprobe_destroy(emd_mvprobe_t *p)
{
    if (!p) return;
    if (p->have_thread) {
        atomic_store_explicit(&p->quit, true, memory_order_release);
        sem_post(&p->sem);
        pthread_join(p->thread, NULL);
    }
    if (p->have_sem) sem_destroy(&p->sem);
    pthread_mutex_destroy(&p->rd_mu);
    avcodec_free_context(&p->ctx);
    av_packet_free(&p->pkt);
    av_frame_free(&p->frame);
    emd_mvgrid_destroy(p->grid);
    free(p->vecs);
    free(p->slots);
    free(p->arena);
    for (int i = 0; i < 3; i++) {
        free(p->snaps[i].cls);
        free(p->snaps[i].eff);
    }
    free(p->wk_fwork);
    free(p->wk_uwork);
    free(p->rd_fwork);
    free(p->rd_uwork);
    free(p);
}
