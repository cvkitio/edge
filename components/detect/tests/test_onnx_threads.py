"""usable_cpus(): the ONNX Runtime pool must fit a container's CPU quota or affinity, not the host's cores."""
import os

import pytest

from cvkit_detect.detectors.onnx import usable_cpus


@pytest.fixture
def affinity(monkeypatch):
    def set_(n):
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(n)), raising=False)
    return set_


def test_cgroup_v2_quota_caps_the_pool(tmp_path, affinity):
    affinity(16)
    (tmp_path / "cpu.max").write_text("200000 100000\n")          # docker run --cpus 2
    assert usable_cpus(cpu_max=str(tmp_path / "cpu.max")) == 2


def test_fractional_quota_rounds_up(tmp_path, affinity):
    affinity(16)
    (tmp_path / "cpu.max").write_text("150000 100000\n")          # --cpus 1.5
    assert usable_cpus(cpu_max=str(tmp_path / "cpu.max")) == 2
    (tmp_path / "cpu.max").write_text("10000 100000\n")           # 0.1 CPU still gets one thread
    assert usable_cpus(cpu_max=str(tmp_path / "cpu.max")) == 1


def test_no_quota_uses_affinity(tmp_path, affinity):
    affinity(2)                                                  # --cpuset-cpus 0,1 or taskset
    (tmp_path / "cpu.max").write_text("max 100000\n")
    assert usable_cpus(cpu_max=str(tmp_path / "cpu.max")) == 2


def test_quota_above_affinity_keeps_affinity(tmp_path, affinity):
    affinity(4)
    (tmp_path / "cpu.max").write_text("800000 100000\n")
    assert usable_cpus(cpu_max=str(tmp_path / "cpu.max")) == 4


def test_cgroup_v1_quota(tmp_path, affinity):
    affinity(16)
    (tmp_path / "q").write_text("300000\n")
    (tmp_path / "p").write_text("100000\n")
    assert usable_cpus(cpu_max=str(tmp_path / "missing"), cfs_quota=str(tmp_path / "q"),
                       cfs_period=str(tmp_path / "p")) == 3
    (tmp_path / "q").write_text("-1\n")                             # v1 "no limit"
    assert usable_cpus(cpu_max=str(tmp_path / "missing"), cfs_quota=str(tmp_path / "q"),
                       cfs_period=str(tmp_path / "p")) == 16


def test_unlimited_host_leaves_onnxruntime_default(tmp_path, affinity, monkeypatch):
    """A bare machine (no quota, every core) must not change: the detector keeps ORT's own default."""
    affinity(os.cpu_count() or 1)
    assert usable_cpus(cpu_max=str(tmp_path / "missing"), cfs_quota=str(tmp_path / "missing"),
                       cfs_period=str(tmp_path / "missing")) == (os.cpu_count() or 1)
