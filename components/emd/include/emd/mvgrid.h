/*
 * emd_mvgrid — motion-vector grid scoring: does the motion travel or sway?
 *
 * The C port of cvkit-detect's MVField (components/detect/cvkit_detect/
 * motionvectors.py). It takes each frame's motion vectors, bins them into a
 * coarse grid and, per cell, compares
 *
 *     efficiency = |sum of the vectors| / sum of |each vector|
 *
 * over a long window (long_s) and chunk by chunk (short_s chunks). Cells are
 * then classed as travel (a person, a car), sway (branches, water) or jitter
 * (IR noise, insects). No libav here: the grid is fed already-extracted
 * vectors, so it is testable and reusable on its own. emd_mvprobe (mvprobe.h)
 * adds the decoder.
 *
 * Window sums are running sums: each frame adds its grid and subtracts the
 * grid of the frame that leaves the window, from a ring of per-frame grids.
 * The chunked sums cannot be kept that way (chunk boundaries follow the start
 * of the window, which moves with every frame), so emd_mvgrid_classes() walks
 * the ring once for them.
 *
 * Results match MVField given identical vectors (to float rounding; the
 * parity test is components/detect/tests/test_mvprobe_parity.py).
 *
 * Not thread-safe: one grid belongs to one thread (classes() uses work
 * space inside the grid).
 */
#ifndef EMD_MVGRID_H
#define EMD_MVGRID_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Tuning; the field names and defaults are MVConfig's. */
typedef struct {
    uint32_t grid_w;         /* cells across; rows follow the aspect ratio      */
    double   long_s;         /* window, longer than a sway period (4.0)        */
    double   short_s;        /* chunk length (0.5)                              */
    double   active_frac;    /* active: motion over long_s >= this x width      */
    double   travel_eff;     /* travel: long-window efficiency >= this          */
    double   sway_eff;       /* sway: long-window efficiency below this ...     */
    double   sway_short_eff; /* ... and chunked efficiency at least this        */
    double   sway_alpha;     /* sway-map learning rate per emd_mvgrid_learn()   */
    double   sway_map_min;   /* a cell is "swaying scenery" above this          */
    bool     global_comp;    /* subtract the median vector (camera movement)    */
    uint32_t queue_max;      /* probe only: access units waiting to be decoded  */
    uint32_t queue_bytes;    /* probe only: bytes of access units waiting       */
    bool     sync;           /* probe only: decode inside feed(), no worker     */
} emd_mvcfg_t;

void emd_mvcfg_default(emd_mvcfg_t *cfg);

/* One motion vector: block centre in pixels (libavcodec's int16 dst_x/dst_y),
 * displacement in pixels (motion_x / motion_scale), weight (block area in
 * 16x16 macroblocks; 1 for unweighted). */
typedef struct {
    int16_t x;
    int16_t y;
    float   dx;
    float   dy;
    float   area;
} emd_mv_t;

/* Tile size for emd_mv_tile(): an H.264 macroblock. */
#define EMD_MV_TILE 16u

/* How many vectors emd_mv_tile() writes for a w x h block (1 for 16x16 or
 * smaller, 16 for 64x64). */
uint32_t emd_mv_tile_count(uint32_t w, uint32_t h);

/* One libavcodec block (centre cx, cy and size w x h in pixels, displacement
 * dx, dy in pixels) as emd_mv_t, split into tiles of at most 16x16.
 *
 * H.264 blocks are 16x16 at most and come out as one vector. An H.265
 * prediction unit can be up to 64x64 (or an AMP shape such as 32x8), wider
 * than a grid cell at sub-stream sizes; binned by its centre, all of its
 * motion would land in one cell. Each tile carries the block's vector and its
 * own share of the area (in 16x16 macroblocks), so the total weight is
 * unchanged. A block with w or h of 0 carries no weight.
 * MVField's counterpart is tile_blocks() in motionvectors.py.
 * Writes emd_mv_tile_count(w, h) vectors to out; returns that count. */
uint32_t emd_mv_tile(int32_t cx, int32_t cy, uint32_t w, uint32_t h, float dx, float dy,
                     emd_mv_t *out);

/* Cell classes. */
enum {
    EMD_MV_INACTIVE = 0,
    EMD_MV_TRAVEL   = 1,
    EMD_MV_SWAY     = 2,
    EMD_MV_JITTER   = 3,
};

/* Per-cell classes over the current window. The caller owns the arrays,
 * each `cap` cells long (cells = gw x gh, row-major). */
typedef struct {
    uint32_t cap;     /* in: cells each array holds                           */
    uint32_t gw, gh;  /* out                                                  */
    uint8_t *cls;     /* out: EMD_MV_*                                        */
    float   *eff;     /* out: long-window efficiency, 0 where inactive        */
    float   *fwork;   /* work space, cap floats (score_box)                   */
    uint32_t *uwork;  /* work space, cap entries (summary)                    */
} emd_mvclasses_t;

typedef struct {
    uint32_t active, travel, sway, jitter;
    uint32_t travel_blob;  /* cells in the largest 8-connected travel region  */
    uint32_t cells;
} emd_mvsummary_t;

typedef struct {
    uint32_t active;  /* active cells inside the box; 0 = the rest is 0      */
    double   travel;  /* share of them that travel                           */
    double   sway;    /* share of them that sway                             */
    float    eff;     /* their median efficiency                             */
} emd_mvbox_t;

typedef struct emd_mvgrid emd_mvgrid_t;

/* NULL on bad arguments or out of memory. */
emd_mvgrid_t *emd_mvgrid_create(const emd_mvcfg_t *cfg, uint32_t width, uint32_t height);
void emd_mvgrid_destroy(emd_mvgrid_t *g);

void     emd_mvgrid_dims(const emd_mvgrid_t *g, uint32_t *gw, uint32_t *gh);
uint32_t emd_mvgrid_width(const emd_mvgrid_t *g);
uint32_t emd_mvgrid_height(const emd_mvgrid_t *g);
/* Frames currently in the window. */
uint32_t emd_mvgrid_frames(const emd_mvgrid_t *g);

/* Add one frame's vectors at time t (seconds, non-decreasing). The vectors
 * are not modified. Returns 0, or -1 if memory ran out (the frame is lost). */
int emd_mvgrid_add(emd_mvgrid_t *g, double t, const emd_mv_t *v, size_t n);

/* Forget the window (a new episode); the sway map stays. */
void emd_mvgrid_reset(emd_mvgrid_t *g);

/* 1: classes written; 0: not a window's worth of frames yet (fewer than 3,
 * or less than half of long_s covered); -1: out->cap too small. */
int emd_mvgrid_classes(emd_mvgrid_t *g, emd_mvclasses_t *out);

/* Fold valid classes into the sway map; share of cells that sway a lot. */
void  emd_mvgrid_learn(emd_mvgrid_t *g, const emd_mvclasses_t *c);
double emd_mvgrid_sway_frac(const emd_mvgrid_t *g);

/* Counts over valid classes. Uses c->uwork. */
void emd_mvclasses_summary(emd_mvclasses_t *c, emd_mvsummary_t *out);

/* How the motion inside a normalised box (x0, y0, x1, y1 in 0..1) behaves.
 * Uses c->fwork. */
void emd_mvclasses_score_box(emd_mvclasses_t *c, double x0, double y0,
                             double x1, double y1, emd_mvbox_t *out);

#ifdef __cplusplus
}
#endif

#endif /* EMD_MVGRID_H */
