/*
 * test_mvgrid.c — motion-vector grid scoring (emd_mvgrid).
 *
 * Mirrors components/detect/tests/test_motionvectors.py, plus checks that only
 * the C side needs (running sums vs a fresh sum, window expiry, ring growth):
 *  - a walking person travels, a swaying tree sways;
 *  - IR noise is jitter, not travel;
 *  - the sway map learns the tree;
 *  - int16 coordinates from libavcodec do not overflow;
 *  - camera shake (the median vector) is removed;
 *  - no score before a window's worth of frames;
 *  - window expiry and running sums agree with a fresh grid;
 *  - score_box edges and summary blobs.
 */
#include <stdarg.h>
#include <stddef.h>
#include <setjmp.h>
#include <stdint.h>
#include <cmocka.h>

#include "emd/mvgrid.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#define W   640
#define H   360
#define FPS 10
#define MAXV 4096
#define PI  3.14159265358979323846

typedef struct {
    emd_mv_t v[MAXV];
    size_t n;
} frame_t;

/* Block centres on a step-pixel lattice inside [x0, x1) x [y0, y1), each
 * with the vector (dx, dy), shifted right by off_x pixels. */
static void add_blocks(frame_t *f, int x0, int y0, int x1, int y1, int step,
                       float off_x, float dx, float dy)
{
    for (int y = y0; y < y1; y += step) {
        for (int x = x0; x < x1; x += step) {
            if (f->n >= MAXV) return;
            emd_mv_t *m = &f->v[f->n++];
            m->x = (int16_t)((float)(x + 8) + off_x);
            m->y = (int16_t)(y + 8);
            m->dx = dx;
            m->dy = dy;
            m->area = 1.0f;
        }
    }
}

/* Every block of the frame with a zero vector, as libavcodec reports them. */
static void add_background(frame_t *f)
{
    add_blocks(f, 0, 0, W, H, 16, 0.0f, 0.0f, 0.0f);
}

typedef struct {
    uint32_t cells;
    uint8_t *cls;
    float *eff, *fwork;
    uint32_t *uwork;
    emd_mvclasses_t c;
} classes_buf_t;

static void cb_init(classes_buf_t *b, uint32_t cap)
{
    b->cls = calloc(cap, 1);
    b->eff = calloc(cap, sizeof(float));
    b->fwork = calloc(cap, sizeof(float));
    b->uwork = calloc(cap, sizeof(uint32_t));
    memset(&b->c, 0, sizeof(b->c));
    b->c.cap = cap;
    b->c.cls = b->cls;
    b->c.eff = b->eff;
    b->c.fwork = b->fwork;
    b->c.uwork = b->uwork;
}

static void cb_free(classes_buf_t *b)
{
    free(b->cls); free(b->eff); free(b->fwork); free(b->uwork);
}

static emd_mvgrid_t *make_grid(uint32_t w, uint32_t h)
{
    emd_mvcfg_t cfg;
    emd_mvcfg_default(&cfg);
    return emd_mvgrid_create(&cfg, w, h);
}

/* ------------------------------------------------------------------------ */

static void test_dims_round_like_python(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(W, H);
    assert_non_null(g);
    uint32_t gw, gh;
    emd_mvgrid_dims(g, &gw, &gh);
    assert_int_equal(gw, 32);
    assert_int_equal(gh, 18);
    emd_mvgrid_destroy(g);
    /* 32 * 400 / 1280 = 10.0; 32 * 360 / 768 = 15.0; 32 * 100 / 640 = 5.0;
     * a 2.5 rounds to 2 (half to even, as Python's round) */
    g = make_grid(64, 5);
    emd_mvgrid_dims(g, &gw, &gh);
    assert_int_equal(gh, 2);
    emd_mvgrid_destroy(g);
    emd_mvcfg_t bad;
    emd_mvcfg_default(&bad);
    assert_null(emd_mvgrid_create(&bad, 0, 10));
    bad.grid_w = 0;
    assert_null(emd_mvgrid_create(&bad, 640, 360));
}

static void test_walker_travels_tree_sways(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(W, H);
    static frame_t f;
    for (int i = 0; i < 6 * FPS; i++) {
        double t = (double)i / FPS;
        float sway = (float)(6.0 * cos(2 * PI * t / 3.0));
        f.n = 0;
        add_background(&f);
        add_blocks(&f, 100, 150, 140, 250, 16, (float)(15.0 * t), 1.5f, 0.0f);
        add_blocks(&f, 400, 20, 600, 140, 16, 0.0f, sway, 0.3f * sway);
        assert_int_equal(emd_mvgrid_add(g, t, f.v, f.n), 0);
    }
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);

    emd_mvbox_t p, tr;
    emd_mvclasses_score_box(&b.c, (100 + 15 * 5) / (double)W, 150 / (double)H,
                            (140 + 15 * 6) / (double)W, 250 / (double)H, &p);
    emd_mvclasses_score_box(&b.c, 400 / (double)W, 20 / (double)H,
                            600 / (double)W, 140 / (double)H, &tr);
    assert_true(p.active > 0);
    assert_true(p.travel > 0.8 && p.eff > 0.9f);
    assert_true(tr.active > 0);
    assert_true(tr.travel < 0.1 && tr.eff < 0.35f);
    assert_true(tr.sway > 0.5);

    emd_mvsummary_t s;
    emd_mvclasses_summary(&b.c, &s);
    assert_true(s.travel > 0 && s.sway > 0);
    assert_int_equal(s.cells, 32 * 18);
    assert_int_equal(s.active, s.travel + s.sway + s.jitter);
    assert_true(s.travel_blob >= 1 && s.travel_blob <= s.travel);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

/* xorshift + Box-Muller: deterministic Gaussian noise */
static uint64_t rng_state = 88172645463325252ull;
static double urand(void)
{
    rng_state ^= rng_state << 13;
    rng_state ^= rng_state >> 7;
    rng_state ^= rng_state << 17;
    return ((double)(rng_state >> 11) + 0.5) / 9007199254740992.0;
}
static float gauss(double sd)
{
    return (float)(sd * sqrt(-2.0 * log(urand())) * cos(2 * PI * urand()));
}

static void test_ir_noise_is_jitter(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(W, H);
    static frame_t f;
    for (int i = 0; i < 5 * FPS; i++) {
        f.n = 0;
        for (int y = 0; y < H; y += 32) {
            for (int x = 0; x < W; x += 32) {
                emd_mv_t *m = &f.v[f.n++];
                m->x = (int16_t)(x + 8);
                m->y = (int16_t)(y + 8);
                m->dx = gauss(3.0);
                m->dy = gauss(3.0);
                m->area = 1.0f;
            }
        }
        emd_mvgrid_add(g, (double)i / FPS, f.v, f.n);
    }
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);
    emd_mvsummary_t s;
    emd_mvclasses_summary(&b.c, &s);
    assert_true(s.active > 0);
    assert_true(s.travel < 0.05 * s.active);
    assert_true(s.travel_blob <= 2);
    assert_true(s.jitter > 0.8 * s.active);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

static void test_sway_map_learns_the_tree(void **state)
{
    (void)state;
    emd_mvcfg_t cfg;
    emd_mvcfg_default(&cfg);
    cfg.sway_alpha = 0.2;
    emd_mvgrid_t *g = emd_mvgrid_create(&cfg, W, H);
    classes_buf_t b;
    cb_init(&b, 1024);
    static frame_t f;
    assert_float_equal(emd_mvgrid_sway_frac(g), 0.0, 1e-9);
    for (int k = 0; k < 10; k++) {
        for (int i = 0; i < 4 * FPS; i++) {
            double t = (double)i / FPS;
            float sway = (float)(6.0 * cos(2 * PI * (t + 4 * k) / 3.0));
            f.n = 0;
            add_background(&f);
            add_blocks(&f, 400, 20, 600, 140, 16, 0.0f, sway, 0.0f);
            emd_mvgrid_add(g, t, f.v, f.n);      /* time restarts, as in the Python test */
        }
        if (emd_mvgrid_classes(g, &b.c) == 1) emd_mvgrid_learn(g, &b.c);
    }
    /* the tree covers about 7 x 10 cells of 32 x 18 */
    double tree = (140.0 / (H / 18.0)) * (200.0 / (W / 32.0)) / (32 * 18);
    double sf = emd_mvgrid_sway_frac(g);
    assert_true(sf > 0.5 * tree && sf < 2 * tree);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

static void test_int16_coordinates_do_not_overflow(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(3840, 2160);
    /* 3000 * 32 = 96000 does not fit int16; the cell must still be 25 */
    emd_mv_t v = { .x = 3000, .y = 2000, .dx = 2.0f, .dy = 0.0f, .area = 50.0f };
    for (int i = 0; i < 40; i++) emd_mvgrid_add(g, (double)i / FPS, &v, 1);
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);
    emd_mvbox_t box;
    emd_mvclasses_score_box(&b.c, 0.75, 0.9, 0.8, 0.95, &box);
    assert_int_equal(box.active, 1);
    assert_float_equal(box.travel, 1.0, 1e-9);
    assert_int_equal(b.cls[16 * 32 + 25], EMD_MV_TRAVEL);   /* y 2000 -> row 16 of 18 */
    /* an out-of-frame coordinate clamps to the edge cell */
    emd_mv_t neg = { .x = -20, .y = 32000, .dx = 1, .dy = 0, .area = 1 };
    assert_int_equal(emd_mvgrid_add(g, 4.0, &neg, 1), 0);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

static void test_camera_shake_removed(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(W, H);
    static frame_t f;
    for (int i = 0; i < 5 * FPS; i++) {
        double t = (double)i / FPS;
        f.n = 0;
        add_blocks(&f, 0, 0, W, H, 16, 0.0f, -2.0f, 0.0f);           /* the mount drifts */
        add_blocks(&f, 100, 150, 140, 250, 16, (float)(15.0 * t), 1.5f - 2.0f, 0.0f);
        emd_mvgrid_add(g, t, f.v, f.n);
    }
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);
    emd_mvsummary_t s;
    emd_mvclasses_summary(&b.c, &s);
    assert_true(s.active < 0.1 * s.cells);
    assert_true(s.travel >= 0.8 * s.active);
    emd_mvbox_t box;
    emd_mvclasses_score_box(&b.c, (100 + 15 * 4) / (double)W, 150 / (double)H,
                            (140 + 15 * 5) / (double)W, 250 / (double)H, &box);
    assert_true(box.travel > 0.8);
    cb_free(&b);
    emd_mvgrid_destroy(g);

    /* without compensation the drifting background is all "travel" */
    emd_mvcfg_t cfg;
    emd_mvcfg_default(&cfg);
    cfg.global_comp = false;
    g = emd_mvgrid_create(&cfg, W, H);
    for (int i = 0; i < 5 * FPS; i++) {
        f.n = 0;
        add_blocks(&f, 0, 0, W, H, 16, 0.0f, -2.0f, 0.0f);
        emd_mvgrid_add(g, (double)i / FPS, f.v, f.n);
    }
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);
    emd_mvclasses_summary(&b.c, &s);
    assert_true(s.travel > 0.9 * s.cells);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

static void test_no_score_before_a_window(void **state)
{
    (void)state;
    emd_mvgrid_t *g = make_grid(W, H);
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 0);
    for (int i = 0; i < 5; i++) emd_mvgrid_add(g, (double)i / FPS, NULL, 0);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 0);        /* 0.4 s < 2 s */
    for (int i = 5; i < 21; i++) emd_mvgrid_add(g, (double)i / FPS, NULL, 0);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);        /* 2.0 s covered */
    /* too small a buffer */
    classes_buf_t small;
    cb_init(&small, 10);
    assert_int_equal(emd_mvgrid_classes(g, &small.c), -1);
    cb_free(&small);
    cb_free(&b);
    emd_mvgrid_destroy(g);
}

static void test_window_expiry_and_running_sums(void **state)
{
    (void)state;
    /* 30 s of a walker at 25 fps (the ring grows past its first size) and a
     * fresh grid given only the last 4 s must agree */
    emd_mvgrid_t *g = make_grid(W, H);
    emd_mvgrid_t *fresh = make_grid(W, H);
    static frame_t f;
    const int fps = 25, n = 30 * fps;
    for (int i = 0; i < n; i++) {
        double t = (double)i / fps;
        f.n = 0;
        add_background(&f);
        add_blocks(&f, 20, 100, 60, 200, 16, (float)fmod(20.0 * t, 560.0), 2.0f, 0.5f);
        add_blocks(&f, 300, 20, 500, 100, 16, 0.0f, (float)(5 * sin(2 * PI * t / 2.0)), 0.0f);
        emd_mvgrid_add(g, t, f.v, f.n);
        if (t >= (double)(n - 1) / fps - 4.5) emd_mvgrid_add(fresh, t, f.v, f.n);   /* expires the same way */
    }
    assert_in_range(emd_mvgrid_frames(g), 4 * fps, 4 * fps + 1);   /* t - oldest <= 4 s */
    assert_int_equal(emd_mvgrid_frames(fresh), emd_mvgrid_frames(g));
    classes_buf_t a, b;
    cb_init(&a, 1024);
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &a.c), 1);
    assert_int_equal(emd_mvgrid_classes(fresh, &b.c), 1);
    assert_memory_equal(a.cls, b.cls, 32 * 18);
    for (int i = 0; i < 32 * 18; i++) assert_float_equal(a.eff[i], b.eff[i], 1e-4);

    /* a gap longer than the window leaves only the new frame */
    emd_mvgrid_add(g, 100.0, f.v, f.n);
    assert_int_equal(emd_mvgrid_frames(g), 1);
    assert_int_equal(emd_mvgrid_classes(g, &a.c), 0);
    /* reset forgets the window */
    emd_mvgrid_reset(fresh);
    assert_int_equal(emd_mvgrid_frames(fresh), 0);
    cb_free(&a);
    cb_free(&b);
    emd_mvgrid_destroy(g);
    emd_mvgrid_destroy(fresh);
}

static void test_score_box_edges_and_blobs(void **state)
{
    (void)state;
    /* hand-made classes: 4 x 3 grid */
    classes_buf_t b;
    cb_init(&b, 12);
    b.c.gw = 4;
    b.c.gh = 3;
    const uint8_t cls[12] = {
        EMD_MV_TRAVEL, EMD_MV_TRAVEL, 0,             EMD_MV_SWAY,
        0,             0,             EMD_MV_TRAVEL, 0,             /* diagonal link */
        EMD_MV_JITTER, 0,             0,             EMD_MV_TRAVEL,
    };
    const float eff[12] = { 0.9f, 0.8f, 0, 0.1f, 0, 0, 0.7f, 0, 0.3f, 0, 0, 0.95f };
    memcpy(b.cls, cls, 12);
    memcpy(b.eff, eff, sizeof(eff));
    emd_mvsummary_t s;
    emd_mvclasses_summary(&b.c, &s);
    assert_int_equal(s.active, 6);
    assert_int_equal(s.travel, 4);
    assert_int_equal(s.sway, 1);
    assert_int_equal(s.jitter, 1);
    assert_int_equal(s.travel_blob, 4);        /* 8-connected: one region */
    assert_memory_equal(b.cls, cls, 12);       /* visited marks cleared */

    emd_mvbox_t box;
    emd_mvclasses_score_box(&b.c, 0, 0, 1, 1, &box);
    assert_int_equal(box.active, 6);
    assert_float_equal(box.eff, (0.7 + 0.8) / 2, 1e-6);   /* even count: mean of middle two */
    assert_float_equal(box.travel, 4.0 / 6.0, 1e-9);
    assert_float_equal(box.sway, 1.0 / 6.0, 1e-9);
    /* a box past the edges clamps; a zero-size box still takes one cell */
    emd_mvclasses_score_box(&b.c, -1, -1, 0, 0, &box);
    assert_int_equal(box.active, 1);
    assert_float_equal(box.eff, 0.9, 1e-6);
    emd_mvclasses_score_box(&b.c, 0.5, 0.5, 9, 9, &box);   /* cols 2..3, rows 1..2 */
    assert_int_equal(box.active, 2);
    emd_mvclasses_score_box(&b.c, 0.26, 0.4, 0.49, 0.6, &box);   /* col 1, row 1: empty */
    assert_int_equal(box.active, 0);
    assert_float_equal(box.eff, 0.0, 1e-9);
    /* NaN does not crash */
    emd_mvclasses_score_box(&b.c, NAN, NAN, NAN, NAN, &box);
    assert_int_equal(box.active, 1);
    cb_free(&b);
}

static void test_median_with_many_equal_values(void **state)
{
    (void)state;
    /* 130k vectors, nearly all zero (a 1080p frame of still 4x4 blocks):
     * the median must stay linear-time and the compensation exact */
    const size_t n = 130000;
    emd_mv_t *v = calloc(n, sizeof(*v));
    for (size_t i = 0; i < n; i++) {
        v[i].x = (int16_t)(i % 1920);
        v[i].y = (int16_t)((i / 1920) * 4 % 1080);
        v[i].area = 0.0625f;
        v[i].dx = (i % 100 == 0) ? 3.0f : 0.0f;
    }
    emd_mvgrid_t *g = make_grid(1920, 1080);
    for (int i = 0; i < 25; i++) assert_int_equal(emd_mvgrid_add(g, i * 0.1, v, n), 0);
    classes_buf_t b;
    cb_init(&b, 1024);
    assert_int_equal(emd_mvgrid_classes(g, &b.c), 1);
    cb_free(&b);
    emd_mvgrid_destroy(g);
    free(v);
}

/* HEVC prediction units larger than 16x16 become 16x16 tiles; H.264 blocks
 * pass through. */
static void test_tiles(void **state)
{
    (void)state;
    emd_mv_t t[16];
    /* H.264 sizes: one vector, area in macroblocks */
    assert_int_equal(emd_mv_tile_count(16, 16), 1);
    assert_int_equal(emd_mv_tile(40, 24, 8, 4, 1.5f, -2.0f, t), 1);
    assert_int_equal(t[0].x, 40);
    assert_int_equal(t[0].y, 24);
    assert_float_equal(t[0].area, 32.0f / 256.0f, 1e-6);
    assert_float_equal(t[0].dx, 1.5f, 0);
    /* a 64x64 PU centred at (96, 64): 16 tiles centred 8 px into each 16x16 */
    assert_int_equal(emd_mv_tile_count(64, 64), 16);
    assert_int_equal(emd_mv_tile(96, 64, 64, 64, 3.0f, 0.5f, t), 16);
    float area = 0.0f;
    for (int i = 0; i < 16; i++) {
        assert_int_equal(t[i].x, 64 + 16 * (i % 4) + 8);
        assert_int_equal(t[i].y, 32 + 16 * (i / 4) + 8);
        assert_float_equal(t[i].dx, 3.0f, 0);
        assert_float_equal(t[i].dy, 0.5f, 0);
        area += t[i].area;
    }
    assert_float_equal(area, 16.0f, 1e-6);   /* the weight is unchanged in total */
    /* AMP 32x8 (2NxnU of a 32x32 CU) at (16, 4): two 16x8 tiles */
    assert_int_equal(emd_mv_tile(16, 4, 32, 8, 1.0f, 1.0f, t), 2);
    assert_int_equal(t[0].x, 8);
    assert_int_equal(t[1].x, 24);
    assert_int_equal(t[0].y, 4);
    assert_float_equal(t[0].area + t[1].area, 1.0f, 1e-6);
    /* 24-wide (AMP 3/4 of 32): a 16 and an 8 */
    assert_int_equal(emd_mv_tile(12, 16, 24, 32, 0.0f, 0.0f, t), 4);
    assert_int_equal(t[0].x, 8);
    assert_int_equal(t[1].x, 20);
    assert_float_equal(t[1].area, 8.0f * 16.0f / 256.0f, 1e-6);
    /* a degenerate block carries no weight */
    assert_int_equal(emd_mv_tile(5, 5, 0, 64, 1.0f, 1.0f, t), 4);
    for (int i = 0; i < 4; i++) assert_float_equal(t[i].area, 0.0f, 0);
    /* centres past int16 are clamped, not wrapped */
    assert_int_equal(emd_mv_tile(40000, -40000, 16, 16, 0.0f, 0.0f, t), 1);
    assert_int_equal(t[0].x, INT16_MAX);
    assert_int_equal(t[0].y, INT16_MIN);
}

/* A 64x64 PU moving across a 640x360 grid (20 px cells) reaches every cell
 * it covers once tiled; binned by its centre it would reach one. */
static void test_tiled_pu_reaches_every_cell_it_covers(void **state)
{
    (void)state;
    emd_mvcfg_t cfg;
    emd_mvcfg_default(&cfg);
    cfg.global_comp = false;
    emd_mvgrid_t *g = emd_mvgrid_create(&cfg, 640, 360);
    emd_mv_t t[16];
    for (int f = 0; f < 40; f++) {
        uint32_t n = emd_mv_tile(320, 180, 64, 64, 4.0f, 0.0f, t);
        assert_int_equal(emd_mvgrid_add(g, f * 0.1, t, n), 0);
    }
    uint8_t cls[32 * 18];
    float eff[32 * 18];
    uint32_t uw[32 * 18];
    emd_mvclasses_t c = { .cap = 32 * 18, .cls = cls, .eff = eff, .uwork = uw };
    assert_int_equal(emd_mvgrid_classes(g, &c), 1);
    emd_mvsummary_t s;
    emd_mvclasses_summary(&c, &s);
    /* x 288..352 and y 148..212 cover columns 14..17 and rows 7..10 */
    assert_int_equal(s.travel, 16);
    assert_int_equal(s.travel_blob, 16);
    emd_mvgrid_destroy(g);
}

int main(void)
{
    const struct CMUnitTest tests[] = {
        cmocka_unit_test(test_dims_round_like_python),
        cmocka_unit_test(test_walker_travels_tree_sways),
        cmocka_unit_test(test_ir_noise_is_jitter),
        cmocka_unit_test(test_sway_map_learns_the_tree),
        cmocka_unit_test(test_int16_coordinates_do_not_overflow),
        cmocka_unit_test(test_camera_shake_removed),
        cmocka_unit_test(test_no_score_before_a_window),
        cmocka_unit_test(test_window_expiry_and_running_sums),
        cmocka_unit_test(test_score_box_edges_and_blobs),
        cmocka_unit_test(test_median_with_many_equal_values),
        cmocka_unit_test(test_tiles),
        cmocka_unit_test(test_tiled_pu_reaches_every_cell_it_covers),
    };
    return cmocka_run_group_tests(tests, NULL, NULL);
}
