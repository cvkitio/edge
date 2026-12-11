"""The heartbeat reports what the detector costs: CPU cores used since the last sample, the cores it may use, memory."""
import time

import pytest

pytest.importorskip("gi")
from cvkit_detect.__main__ import HostMeter  # noqa: E402


def test_host_meter_counts_cpu_used_against_the_limit():
    m = HostMeter()
    end = time.monotonic() + 0.3
    while time.monotonic() < end:     # one core busy for 0.3 s
        sum(range(1000))
    d = m.sample()
    assert 0.5 < d["cpu_cores"] <= 1.3
    assert d["cpu_limit"] > 0 and d["machine_cores"] >= 1
    assert d["mem_mb"] is None or d["mem_mb"] > 1
    time.sleep(0.2)                   # idle: next sample is near zero
    assert m.sample()["cpu_cores"] < 0.3
