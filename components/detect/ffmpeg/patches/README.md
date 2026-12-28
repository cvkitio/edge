# Patches to FFmpeg 7.1.5 (LGPL-2.1-or-later)

These patches modify FFmpeg's libavcodec and are distributed under FFmpeg's own licence, the GNU Lesser
General Public License version 2.1 or (at your option) any later version, not under this repository's
MIT licence. The full text ships with every build in `share/cvkit-ffmpeg/COPYING.LGPLv2.1`.

| Patch | What it does |
|---|---|
| `0001-avcodec-hevc-export-motion-vectors-as-frame-side-dat.patch` | The HEVC decoder exports motion vectors as `AV_FRAME_DATA_MOTION_VECTORS` with `flags2 +export_mvs`, as the H.264 decoder does |
| `0002-avcodec-hevc-add-mvs_only-option-to-skip-pixel-recon.patch` | `mvs_only` decoder option: parse the stream and export the vectors, skip pixel reconstruction |

`../build.sh` applies them to the checksum-pinned FFmpeg 7.1.5 release tarball and builds an LGPL-only,
dynamically linked libavcodec (`libavcodec_cvkit.so.61`): no `--enable-gpl`, `--enable-nonfree` or
`--enable-version3`, checked against `config.h`. It is used only by `libemd_mvprobe.so`, never linked
into the `emd` binary. The same build goes into the Pi's `/opt/cvkit` tarball (`../Dockerfile`) and the
cvkit-detect container image (`../../docker/Dockerfile`); both install these patch files next to the
libraries, in `share/cvkit-ffmpeg/`, with the source location.
