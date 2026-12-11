"""Clip store pruning: by total size, and by age when clips.max_age_s is set (the public demo keeps an hour)."""
import os

from cvkit_detect.clips import prune

NOW = 1_800_000_000.0


def clip(root, cam, name, age_s, size):
    d = os.path.join(root, "demo", cam)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, name + ".mp4")
    with open(p, "wb") as f:
        f.write(b"\0" * size)
    open(p[:-4] + ".json", "w").write("{}")
    os.utime(p, (NOW - age_s, NOW - age_s))
    return p


def test_prune_by_size_only_by_default(tmp_path):
    old = clip(tmp_path, "a", "old", 7200, 1000)
    new = clip(tmp_path, "b", "new", 10, 1000)
    prune(str(tmp_path), max_total_mb=1, now=NOW)            # 2 kB is under 1 MB: nothing goes, however old
    assert os.path.exists(old) and os.path.exists(new)
    prune(str(tmp_path), max_total_mb=0.0015, now=NOW)       # room for one: the oldest goes, with its json
    assert not os.path.exists(old) and not os.path.exists(old[:-4] + ".json") and os.path.exists(new)


def test_prune_by_age_across_cameras(tmp_path):
    old_a = clip(tmp_path, "a", "old", 3700, 1000)
    old_b = clip(tmp_path, "b", "old", 5000, 1000)           # a quiet camera's clip goes too
    young = clip(tmp_path, "a", "young", 3500, 1000)
    prune(str(tmp_path), max_total_mb=1000, max_age_s=3600, now=NOW)
    assert not os.path.exists(old_a) and not os.path.exists(old_b) and not os.path.exists(old_b[:-4] + ".json")
    assert os.path.exists(young)
