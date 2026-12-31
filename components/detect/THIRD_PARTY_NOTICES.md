# Third-party notices: cvkit-detect

cvkit-detect is MIT-licensed (see LICENSE). Each release artefact also contains the software below. Full
licence texts are in the `licenses/` folder of the macOS and Windows bundles, in
`/usr/share/doc/cvkit-detect/copyright` in the Debian package, and in `/usr/share/doc` and each
package's `*.dist-info` folder in the container image.

**Nothing in any artefact is GPL-licensed.** GStreamer and FFmpeg are LGPL and are dynamically linked:
you can replace those libraries with your own builds (relink) by swapping the shared library files.

## In every artefact

| Component | Licence | Notes |
|---|---|---|
| cvkit emd inspector (`emd_inspector.c`) | MIT | Tier 0 motion gate, built as a shared library |
| YOLOX nano / tiny / s ONNX models, Megvii | Apache-2.0 | https://github.com/Megvii-BaseDetection/YOLOX release 0.1.1rc0, checked by SHA-256 |
| Sample video `person-bicycle-car-detection.mp4`, Intel IoT DevKit | CC-BY 4.0 | https://github.com/intel-iot-devkit/sample-videos (commit 5797889). Used unmodified for the demo and the smoke test. |
| nats-py | Apache-2.0 | NATS client |

## macOS (Apple silicon) and Windows bundles

| Component | Licence | Notes |
|---|---|---|
| CPython 3.12 (python-build-standalone, Astral) | PSF-2.0, plus the licences of its bundled libraries (OpenSSL Apache-2.0, SQLite public domain, libffi MIT, zlib, bzip2, xz, Tcl/Tk) | `python/` |
| GStreamer 1.28.9 official wheels (`gstreamer-libs`, `gstreamer-plugins`, `gstreamer-plugins-libs`, `gstreamer-python`, `gstreamer-ext-runtime`, `gstreamer-meta`) | LGPL-2.1-or-later; dependencies under LGPL, MIT, BSD and similar | Without the `gpl` / `gpl-restricted` / `restricted` extras: no GPL plugins (no x264, no "ugly" set). Its FFmpeg (gst-libav) is an LGPL build. |
| PyGObject, pycairo (inside `gstreamer-python`) | LGPL-2.1-or-later / LGPL-2.1 or MPL-1.1 | |
| ONNX Runtime (`onnxruntime` on macOS, `onnxruntime-directml` on Windows) | MIT | DirectML.dll: Microsoft, MIT (DirectML redistributable terms) |
| NumPy | BSD-3-Clause | |
| OpenCV (`opencv-python-headless`) | Apache-2.0; its bundled FFmpeg is an LGPL-2.1 build | |
| protobuf, flatbuffers, packaging, sympy, mpmath, coloredlogs, humanfriendly | BSD-3 / Apache-2.0 / BSD/Apache / BSD / BSD / MIT / MIT | onnxruntime dependencies |
| nats-server 2.15.3, Synadia | Apache-2.0 | `bin/` |

Not included: **PyAV**. Every PyAV binary wheel bundles x264 and x265 (GPL), so the bundles leave it out
and the optional motion-vector shadow scores are off. Detection, gating, events, clips and stills work
without it.

## Linux container image

| Component | Licence | Notes |
|---|---|---|
| Debian trixie base packages (python3, GStreamer core and plugins-base, PyGObject, libjpeg-turbo, tini) | various free licences, see `/usr/share/doc/*/copyright` | |
| GStreamer plugins-good (rtsp, rtp, rtpmanager, udp, isomp4, matroska, jpeg) and plugins-bad (videoparsersbad), Debian 1.26.2 | LGPL-2.1-or-later | Only these plugin files are copied in; the packages' GPL plugins are not. |
| FFmpeg 7.1.5, built in the image | LGPL-2.1-or-later | `--disable-gpl`-equivalent build (no `--enable-gpl`/`--enable-nonfree`): H.264/H.265 decoders only. Source: https://ffmpeg.org/releases/ffmpeg-7.1.5.tar.xz |
| FFmpeg 7.1.5 libavcodec and libavutil, patched (`libavcodec_cvkit.so.61`, `libavutil_cvkit.so.59`), built in the image | LGPL-2.1-or-later | The H.265 motion-vector libraries described below, built by the same `ffmpeg/build.sh`; used only by `libemd_mvprobe.so`. Licence, patches and source location in `/opt/cvkit/ffmpeg/share/cvkit-ffmpeg/`. |
| gst-libav 1.26.2, built in the image | LGPL-2.1-or-later | against the FFmpeg above |
| PyAV 14.2.0, built in the image | BSD-3-Clause | against the FFmpeg above |
| ONNX Runtime, NumPy, OpenCV, nats-py, protobuf, flatbuffers, packaging | as above | |
| nats-server 2.15.3 | Apache-2.0 | `/usr/share/doc/nats-server/LICENSE` |

## Debian package (Raspberry Pi OS)

The package contains cvkit-detect, the inspector library, nats-py 2.17.0 (Apache-2.0), nats-server
2.15.3 (Apache-2.0) and the sample video (CC-BY 4.0). GStreamer, FFmpeg (gst-libav, python3-av), OpenCV
and the Hailo runtime are not in the package: apt installs them from Debian and Raspberry Pi OS as
dependencies, under those packages' own licences.

## H.265 motion-vector libraries (`ffmpeg/`: in the container image, and an optional `/opt/cvkit` tarball for the Pi)

| Component | Licence | Notes |
|---|---|---|
| FFmpeg 7.1.5 libavcodec and libavutil, patched (`libavcodec_cvkit.so.61`, `libavutil_cvkit.so.59`) | LGPL-2.1-or-later | Built by `ffmpeg/build.sh` with no `--enable-gpl`, `--enable-nonfree` or `--enable-version3` (the script checks `config.h`): H.264, HEVC and H.261 decoders only. The two patches in `ffmpeg/patches/` (HEVC motion-vector export and the `mvs_only` option) are under FFmpeg's licence. Source: https://ffmpeg.org/releases/ffmpeg-7.1.5.tar.xz plus those patches. The tarball carries the licence, the patches and the source location in `opt/cvkit/ffmpeg/share/cvkit-ffmpeg/`. |
| `libemd_mvprobe.so` | as this repository | links the libraries above dynamically |

## Not in any artefact: the battery-camera bridge

Battery cameras (`mode = "wake"`) are reached through **Neolink** (AGPL-3.0,
https://github.com/QuantumEntangledAndy/neolink) and an MQTT broker such as **mosquitto** (EPL-2.0 /
EDL-1.0). Both run as their own containers from their upstream images (`examples/battery/`). cvkit-detect
talks to them only over RTSP and MQTT. No code from either is copied into, linked into or shipped with
cvkit. cvkit's MQTT subscriber (`cvkit_detect/wake.py`) is written for cvkit and is MIT like the rest
of this repository.
