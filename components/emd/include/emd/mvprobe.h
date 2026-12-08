/*
 * emd_mvprobe — decode a camera's stream for its motion vectors while the
 * Tier 0 gate is open, and keep an emd_mvgrid (mvgrid.h) up to date.
 *
 * Lives in its own shared library, libemd_mvprobe.so, which links libavcodec
 * (LGPL) dynamically. The static emd binary does not link it, and must not:
 * decoding is forbidden on emd's camera worker (CLAUDE.md invariant 6). The
 * user is cvkit-detect, through ctypes (components/detect/cvkit_detect/
 * motionvectors.py).
 *
 * Codecs: H.264 always. H.265 only with a libavcodec whose HEVC decoder
 * exports motion vectors (cvkit's hevc-export-mvs patch, recognised by its
 * `mvs_only` decoder option, which is then switched on so pixels are never
 * reconstructed). With a stock libavcodec, emd_mvprobe_create() refuses H.265.
 *
 * Threads:
 *   - start / feed / stop belong to ONE thread (the ingest thread). feed()
 *     copies the access unit into a preallocated byte ring and posts a
 *     semaphore: no lock, no allocation. When the ring is full the access
 *     unit is dropped and counted.
 *   - Decoding runs on the probe's own worker thread (or inside feed() when
 *     cfg.sync is set). The worker publishes the cell classes through a
 *     lock-free triple buffer (recomputed at most every 0.2 s of stream time
 *     and on each 1 s tick), the episode through a seqlock after every frame
 *     and the sway fraction through an atomic.
 *   - classes / summary / score_box / stats may be called from any thread.
 *     Readers of the classes snapshot serialise on a mutex among themselves;
 *     the worker never takes it.
 */
#ifndef EMD_MVPROBE_H
#define EMD_MVPROBE_H

#include "emd/mvgrid.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
    EMD_MVCODEC_H264 = 0,
    EMD_MVCODEC_H265 = 1,
} emd_mvcodec_t;

typedef struct {
    uint32_t frames;           /* frames decoded in the episode                */
    uint32_t max_travel_blob;  /* largest travel region at any 1 s tick        */
    uint32_t max_travel;       /* most travel cells at any tick                */
    uint32_t ticks;            /* 1 s ticks with a full window                 */
    double   mean_sway;        /* sway cells, mean over ticks                  */
    double   mean_jitter;      /* jitter cells, mean over ticks                */
    bool     dropped;          /* access units were dropped (queue full)       */
    uint32_t cells;            /* grid size; 0 if no frame was ever decoded    */
} emd_mvepisode_t;

typedef struct {
    uint64_t decoded;      /* frames decoded                                   */
    uint64_t dropped;      /* access units dropped (queue full)                */
    uint64_t mv_frames;    /* decoded frames that carried motion vectors       */
    uint64_t busy_ns;      /* time spent decoding + accumulating               */
    uint64_t queued;       /* access units waiting                             */
    float    sway_frac;    /* NaN until the first frame                        */
    bool     mvs_only;     /* HEVC decoder skips pixel reconstruction          */
} emd_mvstats_t;

typedef struct emd_mvprobe emd_mvprobe_t;

/* NULL if the codec is not supported by this libavcodec, or on error; err
 * (may be NULL) then says why. */
emd_mvprobe_t *emd_mvprobe_create(const emd_mvcfg_t *cfg, emd_mvcodec_t codec,
                                  char *err, size_t errsz);
/* Stops the worker and frees everything. Not concurrently with other calls. */
void emd_mvprobe_destroy(emd_mvprobe_t *p);

/* Whether this libavcodec can give motion vectors for the codec. */
bool emd_mvprobe_codec_supported(emd_mvcodec_t codec);

/* The libavcodec this library runs on, for logs: "libavcodec 61.19.101,
 * LGPL version 2.1 or later" (the version and licence it reports at run
 * time, which is what decides what the process loaded). */
void emd_mvprobe_libav(char *buf, size_t bufsz);

/* --- ingest thread ------------------------------------------------------- */

/* Gate opened at `now` (seconds, any monotonic-enough clock): reset the
 * window and start an episode. Feed the GOP so far right after. No-op while
 * active. */
void emd_mvprobe_start(emd_mvprobe_t *p, double now);
/* One Annex B access unit that arrived at `now`. Returns 0 if queued (or
 * decoded, in sync mode), 1 if ignored (not active), -1 if dropped. */
int emd_mvprobe_feed(emd_mvprobe_t *p, const uint8_t *au, size_t len, double now);
/* Gate closed. Returns true and fills *out with the episode's summary if any
 * frame of it was decoded (frames still queued are not counted). */
bool emd_mvprobe_stop(emd_mvprobe_t *p, double now, emd_mvepisode_t *out);
bool emd_mvprobe_active(const emd_mvprobe_t *p);

/* --- any thread ---------------------------------------------------------- */

/* Copy of the classes after the latest frame (see emd_mvgrid_classes for the
 * return value). */
int  emd_mvprobe_classes(emd_mvprobe_t *p, emd_mvclasses_t *out);
/* 1 and *out filled, or 0 when there is no window of frames yet. */
int  emd_mvprobe_summary(emd_mvprobe_t *p, emd_mvsummary_t *out);
/* 1 and *out filled, or 0 when there is no window of frames yet. */
int  emd_mvprobe_score_box(emd_mvprobe_t *p, double x0, double y0, double x1, double y1,
                           emd_mvbox_t *out);
void emd_mvprobe_stats(emd_mvprobe_t *p, emd_mvstats_t *out);

/* Wait until the worker has handled everything fed so far (tests, tools).
 * Returns true if drained within timeout_ms. */
bool emd_mvprobe_drain(emd_mvprobe_t *p, uint32_t timeout_ms);

#ifdef __cplusplus
}
#endif

#endif /* EMD_MVPROBE_H */
