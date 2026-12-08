"""[gate] mv_confirm_blob: Tier 1 waits for the motion vectors to show something travelling."""

from types import SimpleNamespace

import pytest

pytest.importorskip("gi")
from cvkit_detect.debuglog import DebugLog  # noqa: E402
from cvkit_detect.motion import GateConfig  # noqa: E402
from cvkit_detect.pipeline import CameraPipeline  # noqa: E402


class FakeProbe:
    supported = True

    def __init__(self):
        self.blob = 0

    def summary(self):
        return {"travel_blob": self.blob}


def cam(probe):
    return SimpleNamespace(mv=probe, gcfg=GateConfig(mv_confirm_blob=6, mv_confirm_hold_s=4.0),
                           gate=SimpleNamespace(last_tier1=-1e18), debug=DebugLog(), _mv_checked=0.0,
                           _mv_travel=-1e18, _mv_confirmed=False, tier1_gated=0)


def test_tier1_waits_for_travel_then_holds():
    p = FakeProbe()
    c = cam(p)
    confirm = lambda t: CameraPipeline._mv_confirm(c, t)  # noqa: E731
    assert not confirm(1.0)                       # gate open, leaves swaying: no Tier 1
    p.blob = 3
    assert not confirm(1.5)
    p.blob = 8                                    # someone walks along the fence
    assert confirm(2.0)
    p.blob = 0
    assert confirm(5.0)                           # held mv_confirm_hold_s after the last blob
    assert not confirm(6.5)
    c.gate.last_tier1 = 6.6                       # Tier 1 still tracks a moving object: keep it on
    assert confirm(7.0)
    assert c.tier1_gated == 3


def test_without_motion_vectors_the_gate_alone_decides():
    assert CameraPipeline._mv_confirm(cam(None), 1.0)
    p = FakeProbe()
    p.supported = False
    assert CameraPipeline._mv_confirm(cam(p), 1.0)
