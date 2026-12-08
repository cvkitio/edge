/*
 * bench_mvprobe.c — what emd_mvprobe costs on a clip (a tool, not a test).
 *
 *   bench_mvprobe <h264|h265> <clip.annexb> [fps=15] [loops=3] [mem]
 *
 * With "mem", only the probe runs (worker mode, a fresh process) and the
 * output is the resident memory it added: decoder, queue, grid, snapshots.
 *
 * The clip is a raw Annex B stream with access unit delimiters (ffmpeg:
 * -bsf:v h264_metadata=aud=insert, or hevc_metadata=aud=insert). Prints:
 *   decode_ns     libavcodec alone, same options as the probe (no grid)
 *   probe_ns      the probe in sync mode: decode + vectors + grid + classes
 *   add_ns        emd_mvgrid_add alone, on the clip's stored vectors
 *   classes_ns    emd_mvgrid_classes alone (the probe runs it every 0.2 s)
 *   feed_*        what feed() costs the caller: worker mode vs sync mode
 *   box_ns, summary_ns   score_box() and summary() from another thread
 *   rss_kib       resident memory the probe added (decoder included)
 */
#include "emd/mvprobe.h"

#include <libavcodec/avcodec.h>
#include <libavutil/motion_vector.h>
#include <libavutil/opt.h>

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static long rss_kib(void)
{
    FILE *fp = fopen("/proc/self/statm", "r");
    long pages = 0, res = 0;
    if (fp) {
        if (fscanf(fp, "%ld %ld", &pages, &res) != 2) res = 0;
        fclose(fp);
    }
    return res * 4;   /* 4 KiB pages on the targets measured */
}

typedef struct {
    uint8_t *data;
    size_t len, n, cap;
    size_t *off, *size;
} clip_t;

static int load(clip_t *c, const char *path, int hevc)
{
    FILE *fp = fopen(path, "rb");
    if (!fp) return -1;
    fseek(fp, 0, SEEK_END);
    long sz = ftell(fp);
    fseek(fp, 0, SEEK_SET);
    c->data = malloc((size_t)sz);
    c->len = fread(c->data, 1, (size_t)sz, fp);
    fclose(fp);
    c->cap = 1024;
    c->off = malloc(c->cap * sizeof(size_t));
    c->size = malloc(c->cap * sizeof(size_t));
    c->n = 0;
    for (size_t i = 0; i + 4 < c->len; i++) {
        if (!(c->data[i] == 0 && c->data[i + 1] == 0 && c->data[i + 2] == 1)) continue;
        uint8_t h = c->data[i + 3];
        int aud = hevc ? ((h >> 1) & 0x3f) == 35 : (h & 0x1f) == 9;
        if (!aud) continue;
        if (c->n == c->cap) {
            c->cap *= 2;
            c->off = realloc(c->off, c->cap * sizeof(size_t));
            c->size = realloc(c->size, c->cap * sizeof(size_t));
        }
        c->off[c->n++] = (i > 0 && c->data[i - 1] == 0) ? i - 1 : i;
    }
    for (size_t k = 0; k < c->n; k++)
        c->size[k] = (k + 1 < c->n ? c->off[k + 1] : c->len) - c->off[k];
    return c->n ? 0 : -1;
}

/* Vectors of every frame of the first loop, as the probe converts them. */
typedef struct {
    emd_mv_t *v;
    size_t n, cap;
    size_t *start;      /* frame i: v[start[i] .. start[i + 1]) */
    size_t frames, fcap;
} vecs_t;

static void keep_vectors(vecs_t *vs, const AVFrame *fr)
{
    if (vs->frames + 2 > vs->fcap) {
        vs->fcap = vs->fcap ? vs->fcap * 2 : 1024;
        vs->start = realloc(vs->start, vs->fcap * sizeof(size_t));
    }
    if (vs->frames == 0) vs->start[0] = 0;
    const AVFrameSideData *sd = av_frame_get_side_data(fr, AV_FRAME_DATA_MOTION_VECTORS);
    size_t count = sd ? sd->size / sizeof(AVMotionVector) : 0;
    if (vs->n + count > vs->cap) {
        while (vs->n + count > vs->cap) vs->cap = vs->cap ? vs->cap * 2 : 65536;
        vs->v = realloc(vs->v, vs->cap * sizeof(emd_mv_t));
    }
    const AVMotionVector *mv = sd ? (const AVMotionVector *)sd->data : NULL;
    for (size_t i = 0; i < count; i++) {
        if (mv[i].source >= 0) continue;
        double s = mv[i].motion_scale > 1 ? (double)mv[i].motion_scale : 1.0;
        emd_mv_t *o = &vs->v[vs->n++];
        o->x = mv[i].dst_x;
        o->y = mv[i].dst_y;
        o->dx = (float)((double)mv[i].motion_x / s);
        o->dy = (float)((double)mv[i].motion_y / s);
        o->area = (float)mv[i].w * (float)mv[i].h / 256.0f;
    }
    vs->start[++vs->frames] = vs->n;
}

/* libavcodec alone with the probe's options: the decode floor. */
static double decode_only(const clip_t *c, int hevc, int loops, uint64_t *frames, vecs_t *vs,
                          int *width, int *height)
{
    const AVCodec *dec = avcodec_find_decoder(hevc ? AV_CODEC_ID_HEVC : AV_CODEC_ID_H264);
    AVCodecContext *ctx = avcodec_alloc_context3(dec);
    ctx->thread_count = 1;
    ctx->thread_type = 0;
    ctx->flags2 |= AV_CODEC_FLAG2_EXPORT_MVS;
    ctx->skip_loop_filter = AVDISCARD_ALL;
    AVDictionary *o = NULL;
    if (hevc) av_dict_set(&o, "mvs_only", "1", 0);
    avcodec_open2(ctx, dec, &o);
    av_dict_free(&o);
    AVPacket *pkt = av_packet_alloc();
    AVFrame *fr = av_frame_alloc();
    uint64_t n = 0, t0 = now_ns();
    for (int l = 0; l < loops; l++) {
        for (size_t i = 0; i < c->n; i++) {
            av_new_packet(pkt, (int)c->size[i]);
            memcpy(pkt->data, c->data + c->off[i], c->size[i]);
            avcodec_send_packet(ctx, pkt);
            av_packet_unref(pkt);
            while (avcodec_receive_frame(ctx, fr) == 0) {
                n++;
                *width = fr->width;
                *height = fr->height;
                if (l == 0) keep_vectors(vs, fr);
                av_frame_unref(fr);
            }
        }
    }
    double ns = (double)(now_ns() - t0) / (double)(n ? n : 1);
    *frames = n;
    av_frame_free(&fr);
    av_packet_free(&pkt);
    avcodec_free_context(&ctx);
    return ns;
}

static int cmp_u64(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        fprintf(stderr, "usage: %s <h264|h265> <clip> [fps] [loops]\n", argv[0]);
        return 2;
    }
    int hevc = strcmp(argv[1], "h265") == 0 || strcmp(argv[1], "hevc") == 0;
    double fps = argc > 3 ? atof(argv[3]) : 15.0;
    int loops = argc > 4 ? atoi(argv[4]) : 3;
    clip_t c;
    if (load(&c, argv[2], hevc) != 0) {
        fprintf(stderr, "no access units in %s\n", argv[2]);
        return 1;
    }
    emd_mvcodec_t codec = hevc ? EMD_MVCODEC_H265 : EMD_MVCODEC_H264;
    emd_mvcfg_t cfg;
    emd_mvcfg_default(&cfg);
    char err[160];

    if (argc > 5 && strcmp(argv[5], "mem") == 0) {
        long before = rss_kib();
        emd_mvprobe_t *p = emd_mvprobe_create(&cfg, codec, err, sizeof(err));
        if (!p) return 1;
        emd_mvprobe_start(p, 0.0);
        size_t k = 0;
        for (int l = 0; l < loops; l++) {
            for (size_t i = 0; i < c.n; i++, k++) {
                while (emd_mvprobe_feed(p, c.data + c.off[i], c.size[i], (double)k / fps) < 0)
                    emd_mvprobe_drain(p, 1000);
            }
        }
        emd_mvprobe_drain(p, 60000);
        long after = rss_kib();
        printf("{\"codec\": \"%s\", \"rss_kib\": %ld}\n", hevc ? "h265" : "h264", after - before);
        emd_mvprobe_destroy(p);
        return 0;
    }

    uint64_t dframes = 0;
    vecs_t vs = { 0 };
    int fw = 0, fh = 0;
    double dec_ns = decode_only(&c, hevc, loops, &dframes, &vs, &fw, &fh);

    /* the grid alone on the stored vectors: add per frame; classes, timed
     * per call, every frame here; summary and learn once a second */
    emd_mvgrid_t *g = emd_mvgrid_create(&cfg, (uint32_t)fw, (uint32_t)fh);
    uint32_t cap = cfg.grid_w * cfg.grid_w * 2;
    emd_mvclasses_t cl = { .cap = cap, .cls = calloc(cap, 1), .eff = calloc(cap, sizeof(float)),
                           .fwork = calloc(cap, sizeof(float)), .uwork = calloc(cap, sizeof(uint32_t)) };
    uint64_t add_ns = 0, cls_ns = 0, nvec = 0, ncls = 0;
    size_t gframes = 0;
    for (int l = 0; l < loops; l++) {
        for (size_t i = 0; i < vs.frames; i++, gframes++) {
            uint64_t a = now_ns();
            emd_mvgrid_add(g, (double)gframes / fps, vs.v + vs.start[i], vs.start[i + 1] - vs.start[i]);
            uint64_t b = now_ns();
            if (emd_mvgrid_classes(g, &cl) == 1 && gframes % (size_t)fps == 0) {
                emd_mvsummary_t s0;
                emd_mvclasses_summary(&cl, &s0);
                emd_mvgrid_learn(g, &cl);
            }
            cls_ns += now_ns() - b;
            ncls++;
            add_ns += b - a;
            nvec += vs.start[i + 1] - vs.start[i];
        }
    }
    emd_mvgrid_destroy(g);
    free(cl.cls); free(cl.eff); free(cl.fwork); free(cl.uwork);
    double gf = (double)(gframes ? gframes : 1);

    size_t total = c.n * (size_t)loops;
    uint64_t *lat = malloc(total * sizeof(uint64_t));

    /* sync: feed() decodes */
    cfg.sync = true;
    long rss0 = rss_kib();
    emd_mvprobe_t *p = emd_mvprobe_create(&cfg, codec, err, sizeof(err));
    if (!p) {
        fprintf(stderr, "create: %s\n", err);
        return 1;
    }
    emd_mvprobe_start(p, 0.0);
    size_t k = 0;
    for (int l = 0; l < loops; l++) {
        for (size_t i = 0; i < c.n; i++, k++) {
            uint64_t t0 = now_ns();
            emd_mvprobe_feed(p, c.data + c.off[i], c.size[i], (double)k / fps);
            lat[k] = now_ns() - t0;
        }
    }
    long rss1 = rss_kib();
    emd_mvstats_t st;
    emd_mvprobe_stats(p, &st);
    qsort(lat, total, sizeof(uint64_t), cmp_u64);
    uint64_t sync_p50 = lat[total / 2], sync_p99 = lat[total * 99 / 100];

    /* score_box and summary on the live snapshot */
    emd_mvbox_t box;
    emd_mvsummary_t sum;
    const int reps = 20000;
    uint64_t t0 = now_ns();
    for (int i = 0; i < reps; i++) emd_mvprobe_score_box(p, 0.2, 0.2, 0.6, 0.8, &box);
    double box_ns = (double)(now_ns() - t0) / reps;
    t0 = now_ns();
    for (int i = 0; i < reps; i++) emd_mvprobe_summary(p, &sum);
    double sum_ns = (double)(now_ns() - t0) / reps;
    emd_mvepisode_t ep;
    emd_mvprobe_stop(p, (double)k / fps, &ep);
    double probe_ns = (double)st.busy_ns / (double)(st.decoded ? st.decoded : 1);
    emd_mvprobe_destroy(p);

    /* worker: feed() copies and posts, paced at real time / 8 so the queue
     * does not overflow on slow decodes */
    cfg.sync = false;
    p = emd_mvprobe_create(&cfg, codec, err, sizeof(err));
    emd_mvprobe_start(p, 0.0);
    k = 0;
    uint64_t wall0 = now_ns();
    for (int l = 0; l < loops; l++) {
        for (size_t i = 0; i < c.n; i++, k++) {
            uint64_t a = now_ns();
            while (emd_mvprobe_feed(p, c.data + c.off[i], c.size[i], (double)k / fps) < 0)
                emd_mvprobe_drain(p, 1000);       /* queue full: wait, count it below */
            lat[k] = now_ns() - a;
            emd_mvstats_t q;
            emd_mvprobe_stats(p, &q);
            if (q.queued > 30) emd_mvprobe_drain(p, 1000);
        }
    }
    emd_mvprobe_drain(p, 60000);
    double wall_ns = (double)(now_ns() - wall0);
    emd_mvstats_t st2;
    emd_mvprobe_stats(p, &st2);
    qsort(lat, total, sizeof(uint64_t), cmp_u64);
    emd_mvprobe_destroy(p);

    printf("{\"codec\": \"%s\", \"aus\": %zu, \"frames\": %llu, \"mv_frames\": %llu, "
           "\"decode_ns\": %.0f, \"probe_ns\": %.0f, \"add_ns\": %.0f, \"classes_ns\": %.0f, \"vectors\": %.0f, "
           "\"feed_sync_p50_ns\": %llu, \"feed_sync_p99_ns\": %llu, "
           "\"feed_worker_p50_ns\": %llu, \"feed_worker_p99_ns\": %llu, "
           "\"worker_dropped\": %llu, \"worker_wall_ns_per_frame\": %.0f, "
           "\"box_ns\": %.0f, \"summary_ns\": %.0f, \"rss_kib\": %ld, "
           "\"max_travel\": %u, \"mvs_only\": %s}\n",
           hevc ? "h265" : "h264", total, (unsigned long long)st.decoded,
           (unsigned long long)st.mv_frames, dec_ns, probe_ns, (double)add_ns / gf, (double)cls_ns / (double)(ncls ? ncls : 1),
           (double)nvec / gf,
           (unsigned long long)sync_p50, (unsigned long long)sync_p99,
           (unsigned long long)lat[total / 2], (unsigned long long)lat[total * 99 / 100],
           (unsigned long long)st2.dropped, wall_ns / (double)(st2.decoded ? st2.decoded : 1),
           box_ns, sum_ns, rss1 - rss0, ep.max_travel, st.mvs_only ? "true" : "false");
    (void)dframes;
    free(vs.v);
    free(vs.start);
    free(lat);
    free(c.data);
    free(c.off);
    free(c.size);
    return 0;
}
