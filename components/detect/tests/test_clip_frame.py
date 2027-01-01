"""edge.frame: the frame at t seconds into a clip, decoded on the box, for the console's zoom into part of it."""
import os
import subprocess

import pytest

pytest.importorskip("gi")
from cvkit_detect.thumbs import clip_frame_jpeg  # noqa: E402

import gi  # noqa: E402
gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """3 s of 320x180 test pattern at 10 fps, H.264 in MP4, 1 s GOP like the demo feeds. The detector image has
    decoders but no encoder: CVKIT_TEST_H264_MP4 can name a clip made elsewhere, e.g.
    ffmpeg -f lavfi -i testsrc2=size=320x180:rate=10 -t 3 -c:v libx264 -g 10 -bf 0 -pix_fmt yuv420p c.mp4"""
    if os.environ.get("CVKIT_TEST_H264_MP4"):
        return os.environ["CVKIT_TEST_H264_MP4"]
    Gst.init(None)
    if not Gst.ElementFactory.find("x264enc") and not Gst.ElementFactory.find("openh264enc"):
        pytest.skip("no H.264 encoder in this GStreamer")
    enc = "x264enc key-int-max=10 bframes=0" if Gst.ElementFactory.find("x264enc") else "openh264enc gop-size=10"
    path = str(tmp_path_factory.mktemp("clips") / "c.mp4")
    subprocess.run(["gst-launch-1.0", "-q", "videotestsrc", "num-buffers=30", "pattern=ball", "!",
                    "video/x-raw,width=320,height=180,framerate=10/1", "!", *enc.split(), "!", "h264parse", "!",
                    "mp4mux", "!", "filesink", f"location={path}"], check=True, timeout=60)
    return path


def test_frame_at_t_is_a_full_size_jpeg(clip):
    from PIL import Image
    import io
    a, b = clip_frame_jpeg(clip, 0.0), clip_frame_jpeg(clip, 2.05)     # 2.05: mid-GOP, needs the accurate seek
    for j in (a, b):
        assert j[:2] == b"\xff\xd8" and Image.open(io.BytesIO(j)).size == (320, 180)
    assert a != b                                                     # the ball has moved


def test_missing_clip_raises(tmp_path):
    with pytest.raises(RuntimeError):
        clip_frame_jpeg(os.path.join(tmp_path, "nope.mp4"), 1.0, timeout_s=3)
