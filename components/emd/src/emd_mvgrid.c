/*
 * emd_mvgrid — motion-vector grid scoring (see emd/mvgrid.h).
 *
 * Arithmetic follows MVField in components/detect/cvkit_detect/motionvectors.py
 * step for step, in float32 where numpy works in float32, so the two agree
 * to float rounding. The window sums are kept in double so that adding and
 * later subtracting a frame leaves no drift worth measuring.
 */
#include "emd/mvgrid.h"

#include <math.h>
#include <stdlib.h>
#include <string.h>

#define RING_MIN 16u
#define RING_MAX 4096u   /* 4 s at 1000 fps; a hard stop against bad clocks */

struct emd_mvgrid {
    emd_mvcfg_t cfg;
    uint32_t width, height;
    uint32_t gw, gh, cells;

    /* ring of per-frame grids, oldest at head */
    uint32_t ring_cap, ring_head, ring_n;
    double  *ring_t;
    float   *ring_vec;   /* ring_cap x cells x 2 */
    float   *ring_mag;   /* ring_cap x cells     */

    double  *sum_v;      /* cells x 2: running vector sums over the window */
    double  *sum_m;      /* cells: running magnitude sums                  */
    float   *sway_map;   /* cells                                          */

    float   *cv;         /* cells x 2: classes() chunk accumulator         */
    float   *chunk;      /* cells                                          */

    float   *med;        /* add(): median work space, med_cap floats       */
    size_t   med_cap;
};

void emd_mvcfg_default(emd_mvcfg_t *cfg)
{
    cfg->grid_w         = 32;
    cfg->long_s         = 4.0;
    cfg->short_s        = 0.5;
    cfg->active_frac    = 0.006;
    cfg->travel_eff     = 0.6;
    cfg->sway_eff       = 0.35;
    cfg->sway_short_eff = 0.6;
    cfg->sway_alpha     = 0.05;
    cfg->sway_map_min   = 0.3;
    cfg->global_comp    = true;
    cfg->queue_max      = 120;
    cfg->queue_bytes    = 2u << 20;
    cfg->sync           = false;
}

/* ---- tiles ------------------------------------------------------------- */

static uint32_t tiles_along(uint32_t n)
{
    return n > EMD_MV_TILE ? (n + EMD_MV_TILE - 1) / EMD_MV_TILE : 1;
}

static int16_t clamp16(int32_t v)
{
    return (int16_t)(v < INT16_MIN ? INT16_MIN : v > INT16_MAX ? INT16_MAX : v);
}

uint32_t emd_mv_tile_count(uint32_t w, uint32_t h)
{
    return tiles_along(w) * tiles_along(h);
}

uint32_t emd_mv_tile(int32_t cx, int32_t cy, uint32_t w, uint32_t h, float dx, float dy,
                     emd_mv_t *out)
{
    const uint32_t nx = tiles_along(w), ny = tiles_along(h);
    const float mb = (float)(EMD_MV_TILE * EMD_MV_TILE);
    if (nx == 1 && ny == 1) {
        out[0] = (emd_mv_t){ .x = clamp16(cx), .y = clamp16(cy), .dx = dx, .dy = dy,
                             .area = (float)w * (float)h / mb };
        return 1;
    }
    /* the block's top-left corner; libavcodec puts dst at x0 + w / 2 */
    const int32_t x0 = cx - (int32_t)(w / 2), y0 = cy - (int32_t)(h / 2);
    uint32_t k = 0;
    for (uint32_t ty = 0; ty < ny; ty++) {
        uint32_t th = h - ty * EMD_MV_TILE < EMD_MV_TILE ? h - ty * EMD_MV_TILE : EMD_MV_TILE;
        if (ny == 1) th = h;
        for (uint32_t tx = 0; tx < nx; tx++) {
            uint32_t tw = w - tx * EMD_MV_TILE < EMD_MV_TILE ? w - tx * EMD_MV_TILE : EMD_MV_TILE;
            if (nx == 1) tw = w;
            out[k++] = (emd_mv_t){
                .x    = clamp16(x0 + (int32_t)(tx * EMD_MV_TILE + tw / 2)),
                .y    = clamp16(y0 + (int32_t)(ty * EMD_MV_TILE + th / 2)),
                .dx   = dx,
                .dy   = dy,
                .area = (float)tw * (float)th / mb,
            };
        }
    }
    return k;
}

emd_mvgrid_t *emd_mvgrid_create(const emd_mvcfg_t *cfg, uint32_t width, uint32_t height)
{
    if (!cfg || width == 0 || height == 0 || cfg->grid_w == 0 || cfg->grid_w > 1024 ||
        !(cfg->long_s > 0.0) || !(cfg->short_s > 0.0))
        return NULL;
    /* Python's round(): half to even, which nearbyint gives in the default
     * rounding mode. */
    double rows = nearbyint((double)cfg->grid_w * (double)height / (double)width);
    if (rows < 1.0) rows = 1.0;
    if (rows > 4096.0) return NULL;

    emd_mvgrid_t *g = calloc(1, sizeof(*g));
    if (!g) return NULL;
    g->cfg    = *cfg;
    g->width  = width;
    g->height = height;
    g->gw     = cfg->grid_w;
    g->gh     = (uint32_t)rows;
    g->cells  = g->gw * g->gh;

    g->ring_cap = RING_MIN;
    g->ring_t   = calloc(g->ring_cap, sizeof(double));
    g->ring_vec = calloc((size_t)g->ring_cap * g->cells * 2, sizeof(float));
    g->ring_mag = calloc((size_t)g->ring_cap * g->cells, sizeof(float));
    g->sum_v    = calloc((size_t)g->cells * 2, sizeof(double));
    g->sum_m    = calloc(g->cells, sizeof(double));
    g->sway_map = calloc(g->cells, sizeof(float));
    g->cv       = calloc((size_t)g->cells * 2, sizeof(float));
    g->chunk    = calloc(g->cells, sizeof(float));
    if (!g->ring_t || !g->ring_vec || !g->ring_mag || !g->sum_v || !g->sum_m ||
        !g->sway_map || !g->cv || !g->chunk) {
        emd_mvgrid_destroy(g);
        return NULL;
    }
    return g;
}

void emd_mvgrid_destroy(emd_mvgrid_t *g)
{
    if (!g) return;
    free(g->ring_t);
    free(g->ring_vec);
    free(g->ring_mag);
    free(g->sum_v);
    free(g->sum_m);
    free(g->sway_map);
    free(g->cv);
    free(g->chunk);
    free(g->med);
    free(g);
}

void emd_mvgrid_dims(const emd_mvgrid_t *g, uint32_t *gw, uint32_t *gh)
{
    if (gw) *gw = g->gw;
    if (gh) *gh = g->gh;
}

uint32_t emd_mvgrid_width(const emd_mvgrid_t *g)  { return g->width; }
uint32_t emd_mvgrid_height(const emd_mvgrid_t *g) { return g->height; }
uint32_t emd_mvgrid_frames(const emd_mvgrid_t *g) { return g->ring_n; }

void emd_mvgrid_reset(emd_mvgrid_t *g)
{
    g->ring_head = 0;
    g->ring_n    = 0;
    memset(g->sum_v, 0, (size_t)g->cells * 2 * sizeof(double));
    memset(g->sum_m, 0, (size_t)g->cells * sizeof(double));
}

/* |(x, y)|. In double, then rounded once: the same float as numpy's float32
 * hypot for any vector a frame can hold, at a fraction of hypotf's cost
 * (hypotf guards against overflow and underflow that cannot happen here). */
static inline float hyp(float x, float y)
{
    double dx = (double)x, dy = (double)y;
    return (float)sqrt(dx * dx + dy * dy);
}

/* ---- median (numpy semantics: mean of the two middle values when even) -- */

static void fswap(float *a, float *b) { float t = *a; *a = *b; *b = t; }

/* Partially sorts a[0..n) so that a[k] is the k-th smallest. Three-way
 * partition: a frame's vectors are mostly exact zeros (still background), and
 * a two-way partition goes quadratic on runs of equal keys. */
static void nth_element(float *a, size_t n, size_t k)
{
    size_t lo = 0, hi = n - 1;
    while (hi > lo) {
        size_t mid = lo + (hi - lo) / 2;
        float x = a[lo], y = a[mid], z = a[hi];
        float pivot = (x < y) ? ((y < z) ? y : (x < z ? z : x))
                              : ((x < z) ? x : (y < z ? z : y));
        /* [lo, lt) < pivot, [lt, i) == pivot, (gt, hi] > pivot */
        size_t lt = lo, i = lo, gt = hi;
        while (i <= gt) {
            if (a[i] < pivot) {
                fswap(&a[i++], &a[lt++]);
            } else if (a[i] > pivot) {
                fswap(&a[i], &a[gt]);
                if (gt == 0) break;
                gt--;
            } else {
                i++;
            }
        }
        if (k < lt)      hi = lt - 1;
        else if (k > gt) lo = gt + 1;
        else             return;
    }
}

static float median_inplace(float *a, size_t n)
{
    size_t k = n / 2;
    nth_element(a, n, k);
    float hi = a[k];
    if (n & 1u) return hi;
    float lo = a[0];
    for (size_t i = 1; i < k; i++) if (a[i] > lo) lo = a[i];
    return (lo + hi) / 2.0f;
}

static int grow_med(emd_mvgrid_t *g, size_t n)
{
    if (n <= g->med_cap) return 0;
    size_t cap = g->med_cap ? g->med_cap : 1024;
    while (cap < n) cap *= 2;
    float *m = realloc(g->med, cap * sizeof(float));
    if (!m) return -1;
    g->med = m;
    g->med_cap = cap;
    return 0;
}

/* ---- ring --------------------------------------------------------------- */

static int grow_ring(emd_mvgrid_t *g)
{
    if (g->ring_cap >= RING_MAX) return -1;
    uint32_t cap = g->ring_cap * 2;
    size_t cells = g->cells;
    double *t = calloc(cap, sizeof(double));
    float *vec = calloc((size_t)cap * cells * 2, sizeof(float));
    float *mag = calloc((size_t)cap * cells, sizeof(float));
    if (!t || !vec || !mag) {
        free(t); free(vec); free(mag);
        return -1;
    }
    /* unroll into linear order, oldest first */
    for (uint32_t i = 0; i < g->ring_n; i++) {
        uint32_t src = (g->ring_head + i) % g->ring_cap;
        t[i] = g->ring_t[src];
        memcpy(vec + (size_t)i * cells * 2, g->ring_vec + (size_t)src * cells * 2,
               cells * 2 * sizeof(float));
        memcpy(mag + (size_t)i * cells, g->ring_mag + (size_t)src * cells,
               cells * sizeof(float));
    }
    free(g->ring_t); free(g->ring_vec); free(g->ring_mag);
    g->ring_t = t; g->ring_vec = vec; g->ring_mag = mag;
    g->ring_cap = cap;
    g->ring_head = 0;
    return 0;
}

static void sums_apply(emd_mvgrid_t *g, uint32_t slot, double sign)
{
    const float *vec = g->ring_vec + (size_t)slot * g->cells * 2;
    const float *mag = g->ring_mag + (size_t)slot * g->cells;
    for (uint32_t c = 0; c < g->cells; c++) {
        g->sum_v[2 * c]     += sign * (double)vec[2 * c];
        g->sum_v[2 * c + 1] += sign * (double)vec[2 * c + 1];
        g->sum_m[c]         += sign * (double)mag[c];
    }
}

int emd_mvgrid_add(emd_mvgrid_t *g, double t, const emd_mv_t *v, size_t n)
{
    if (g->ring_n == g->ring_cap && grow_ring(g) != 0) {
        /* full at RING_MAX: make room by dropping the oldest frame */
        sums_apply(g, g->ring_head, -1.0);
        g->ring_head = (g->ring_head + 1) % g->ring_cap;
        g->ring_n--;
    }
    uint32_t slot = (g->ring_head + g->ring_n) % g->ring_cap;
    float *vec = g->ring_vec + (size_t)slot * g->cells * 2;
    float *mag = g->ring_mag + (size_t)slot * g->cells;
    memset(vec, 0, (size_t)g->cells * 2 * sizeof(float));
    memset(mag, 0, (size_t)g->cells * sizeof(float));

    if (n > 0) {
        /* The camera itself moving (a mount shaking in wind, PTZ drift)
         * shifts every block the same way; the median over all blocks is
         * that shift (0 for a still camera). */
        float mx = 0.0f, my = 0.0f;
        if (g->cfg.global_comp && n >= 8) {
            if (grow_med(g, n) != 0) return -1;
            for (size_t i = 0; i < n; i++) g->med[i] = v[i].dx;
            mx = median_inplace(g->med, n);
            for (size_t i = 0; i < n; i++) g->med[i] = v[i].dy;
            my = median_inplace(g->med, n);
        }
        const float fgw = (float)g->gw, fgh = (float)g->gh;
        const float fw = (float)g->width, fh = (float)g->height;
        const int32_t maxx = (int32_t)g->gw - 1, maxy = (int32_t)g->gh - 1;
        for (size_t i = 0; i < n; i++) {
            /* float first, as MVField: x * grid_w overflows int16 past 1024 px */
            float fx = (float)v[i].x * fgw / fw;
            float fy = (float)v[i].y * fgh / fh;
            int32_t cx = (int32_t)fx;   /* truncation toward zero, as astype(int) */
            int32_t cy = (int32_t)fy;
            if (cx < 0) cx = 0;
            if (cx > maxx) cx = maxx;
            if (cy < 0) cy = 0;
            if (cy > maxy) cy = maxy;
            float dx = (v[i].dx - mx) * v[i].area;
            float dy = (v[i].dy - my) * v[i].area;
            size_t c = (size_t)cy * g->gw + (size_t)cx;
            vec[2 * c]     += dx;
            vec[2 * c + 1] += dy;
            mag[c]         += hyp(dx, dy);
        }
    }
    g->ring_t[slot] = t;
    g->ring_n++;
    sums_apply(g, slot, 1.0);

    while (g->ring_n > 0 && t - g->ring_t[g->ring_head] > g->cfg.long_s) {
        sums_apply(g, g->ring_head, -1.0);
        g->ring_head = (g->ring_head + 1) % g->ring_cap;
        g->ring_n--;
    }
    if (g->ring_n == 1) {
        /* a gap emptied the window: restart the sums from this frame alone so
         * that rounding never accumulates across episodes */
        memset(g->sum_v, 0, (size_t)g->cells * 2 * sizeof(double));
        memset(g->sum_m, 0, (size_t)g->cells * sizeof(double));
        sums_apply(g, g->ring_head, 1.0);
    }
    return 0;
}

/* ---- classes ------------------------------------------------------------ */

/* dst += src; restrict lets the compiler vectorise it */
static void accumulate(float *restrict dst, const float *restrict src, uint32_t n)
{
    for (uint32_t i = 0; i < n; i++) dst[i] += src[i];
}

int emd_mvgrid_classes(emd_mvgrid_t *g, emd_mvclasses_t *out)
{
    if (g->ring_n < 3) return 0;
    const double t0 = g->ring_t[g->ring_head];
    const double t1 = g->ring_t[(g->ring_head + g->ring_n - 1) % g->ring_cap];
    const double span = t1 - t0;
    if (span < 0.5 * g->cfg.long_s) return 0;
    if (out->cap < g->cells) return -1;
    out->gw = g->gw;
    out->gh = g->gh;

    /* Chunked: the vector sum of each short chunk, then the magnitudes of
     * those sums added up. Chunks start at the oldest frame in the window. */
    const uint32_t cells = g->cells;
    float *cv = g->cv, *chunk = g->chunk;
    memset(cv, 0, (size_t)cells * 2 * sizeof(float));
    memset(chunk, 0, (size_t)cells * sizeof(float));
    long k = 0;
    for (uint32_t i = 0; i < g->ring_n; i++) {
        uint32_t slot = (g->ring_head + i) % g->ring_cap;
        long kk = (long)((g->ring_t[slot] - t0) / g->cfg.short_s);
        if (kk != k) {
            for (uint32_t c = 0; c < cells; c++) {
                chunk[c] += hyp(cv[2 * c], cv[2 * c + 1]);
                cv[2 * c] = 0.0f;
                cv[2 * c + 1] = 0.0f;
            }
            k = kk;
        }
        accumulate(cv, g->ring_vec + (size_t)slot * cells * 2, 2 * cells);
    }
    for (uint32_t c = 0; c < cells; c++) chunk[c] += hyp(cv[2 * c], cv[2 * c + 1]);

    /* scale the threshold to the window actually covered (an episode's
     * start is short) */
    const float thr = (float)(g->cfg.active_frac * (double)g->width * (span / g->cfg.long_s));
    const float travel_eff = (float)g->cfg.travel_eff;
    const float sway_eff = (float)g->cfg.sway_eff;
    const float sway_short = (float)g->cfg.sway_short_eff;
    for (uint32_t c = 0; c < cells; c++) {
        float m = (float)(g->sum_m[c] > 0.0 ? g->sum_m[c] : 0.0);
        if (!(m >= thr)) {
            out->cls[c] = EMD_MV_INACTIVE;
            out->eff[c] = 0.0f;
            continue;
        }
        float vx = (float)g->sum_v[2 * c], vy = (float)g->sum_v[2 * c + 1];
        float den = m > 1e-6f ? m : 1e-6f;
        float eff = hyp(vx, vy) / den;
        float eff_s = chunk[c] / den;
        out->eff[c] = eff;
        if (eff >= travel_eff)                          out->cls[c] = EMD_MV_TRAVEL;
        else if (eff < sway_eff && eff_s >= sway_short) out->cls[c] = EMD_MV_SWAY;
        else                                            out->cls[c] = EMD_MV_JITTER;
    }
    return 1;
}

void emd_mvgrid_learn(emd_mvgrid_t *g, const emd_mvclasses_t *c)
{
    if (c->gw != g->gw || c->gh != g->gh) return;
    const float a = (float)g->cfg.sway_alpha;
    const float keep = (float)(1.0 - g->cfg.sway_alpha);
    for (uint32_t i = 0; i < g->cells; i++) {
        float s = c->cls[i] == EMD_MV_SWAY ? 1.0f : 0.0f;
        g->sway_map[i] = keep * g->sway_map[i] + a * s;
    }
}

double emd_mvgrid_sway_frac(const emd_mvgrid_t *g)
{
    const float min = (float)g->cfg.sway_map_min;
    uint32_t n = 0;
    for (uint32_t i = 0; i < g->cells; i++) n += g->sway_map[i] >= min;
    return (double)n / (double)g->cells;
}

/* ---- summary and boxes ---------------------------------------------------- */

#define VISITED 0x80u

/* Largest 8-connected region of travel cells (cv2.connectedComponents,
 * connectivity 8). Marks cells with VISITED while it runs, then clears it. */
static uint32_t largest_travel_blob(emd_mvclasses_t *c)
{
    const uint32_t gw = c->gw, gh = c->gh, cells = gw * gh;
    uint32_t best = 0;
    for (uint32_t s = 0; s < cells; s++) {
        if (c->cls[s] != EMD_MV_TRAVEL) continue;
        uint32_t top = 0, size = 0;
        c->cls[s] |= VISITED;
        c->uwork[top++] = s;
        while (top > 0) {
            uint32_t p = c->uwork[--top];
            size++;
            int32_t px = (int32_t)(p % gw), py = (int32_t)(p / gw);
            for (int32_t dy = -1; dy <= 1; dy++) {
                for (int32_t dx = -1; dx <= 1; dx++) {
                    int32_t nx = px + dx, ny = py + dy;
                    if (nx < 0 || ny < 0 || nx >= (int32_t)gw || ny >= (int32_t)gh) continue;
                    uint32_t q = (uint32_t)ny * gw + (uint32_t)nx;
                    if (c->cls[q] != EMD_MV_TRAVEL) continue;   /* other class or visited */
                    c->cls[q] |= VISITED;
                    c->uwork[top++] = q;                       /* each cell pushed once */
                }
            }
        }
        if (size > best) best = size;
    }
    for (uint32_t s = 0; s < cells; s++) c->cls[s] &= (uint8_t)~VISITED;
    return best;
}

void emd_mvclasses_summary(emd_mvclasses_t *c, emd_mvsummary_t *out)
{
    memset(out, 0, sizeof(*out));
    const uint32_t cells = c->gw * c->gh;
    out->cells = cells;
    for (uint32_t i = 0; i < cells; i++) {
        switch (c->cls[i]) {
        case EMD_MV_TRAVEL: out->travel++; out->active++; break;
        case EMD_MV_SWAY:   out->sway++;   out->active++; break;
        case EMD_MV_JITTER: out->jitter++; out->active++; break;
        default: break;
        }
    }
    out->travel_blob = out->travel ? largest_travel_blob(c) : 0;
}

/* Python's slice(max(0, int(a * n)), max(1, ceil(b * n))) clamped to [0, n]. */
static void box_range(double a, double b, uint32_t n, uint32_t *lo, uint32_t *hi)
{
    double fa = a * (double)n, fb = ceil(b * (double)n);
    if (!(fa > 0.0)) fa = 0.0;          /* also catches NaN */
    if (!(fb > 1.0)) fb = 1.0;
    if (fa > (double)n) fa = (double)n;
    if (fb > (double)n) fb = (double)n;
    *lo = (uint32_t)fa;                 /* truncation, as int() */
    *hi = (uint32_t)fb;
}

void emd_mvclasses_score_box(emd_mvclasses_t *c, double x0, double y0,
                             double x1, double y1, emd_mvbox_t *out)
{
    memset(out, 0, sizeof(*out));
    uint32_t r0, r1, c0, c1;
    box_range(y0, y1, c->gh, &r0, &r1);
    box_range(x0, x1, c->gw, &c0, &c1);
    uint32_t n = 0, travel = 0, sway = 0;
    for (uint32_t r = r0; r < r1; r++) {
        for (uint32_t col = c0; col < c1; col++) {
            uint32_t i = r * c->gw + col;
            if (c->cls[i] == EMD_MV_INACTIVE) continue;
            travel += c->cls[i] == EMD_MV_TRAVEL;
            sway   += c->cls[i] == EMD_MV_SWAY;
            c->fwork[n++] = c->eff[i];
        }
    }
    if (n == 0) return;
    out->active = n;
    out->travel = (double)travel / (double)n;
    out->sway   = (double)sway / (double)n;
    out->eff    = median_inplace(c->fwork, n);
}
