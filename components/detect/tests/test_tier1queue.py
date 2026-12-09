from cvkit_detect.tier1queue import Backlog, CaptureClock


def gop(n_gops, per=10, size=100):
    return [(bytes(size), i % per == 0) for i in range(n_gops * per)]


def test_backlog_starts_at_a_keyframe_and_replays_in_order():
    b = Backlog()
    b.put(b"p", False, 0.0)                       # no keyframe yet: nothing to decode from
    assert not b
    b.put(b"k", True, 1.0); b.put(b"p1", False, 1.1); b.put(b"p2", False, 1.2)
    assert [f.au for f in b.take(2)] == [b"k", b"p1"] and len(b) == 1
    assert b.take(5)[0].ts == 1.2 and not b


def test_backlog_age_limit_drops_whole_gops_and_counts_them():
    b = Backlog(max_s=2.0)
    for i, (au, key) in enumerate(gop(5)):        # 5 GOPs of 1 s at 10 fps
        b.put(au, key, i / 10)
    assert b.q[0].key                             # still decodable
    assert b.age(4.9) <= 2.0
    assert b.dropped == 30 and len(b) == 20       # three oldest GOPs skipped, and counted


def test_backlog_size_limit_keeps_the_newest_gop():
    b = Backlog(max_s=100, max_bytes=1500)
    for i, (au, key) in enumerate(gop(3, size=100)):   # 1000 bytes a GOP
        b.put(au, key, i / 10)
    assert b.bytes <= 1500 and b.q[0].key and len(b) == 10 and b.dropped == 20
    big = Backlog(max_s=100, max_bytes=10)
    for i, (au, key) in enumerate(gop(1)):        # one GOP over the limit: kept (nothing older to drop)
        big.put(au, key, i)
    assert len(big) == 10 and big.dropped == 0


def test_seed_from_gop_then_counts_queued():
    b = Backlog()
    b.seed([(b"k", True), (b"p", False)], 5.0)
    assert len(b) == 2 and b.queued == 2 and b.age(6.0) == 1.0


def test_capture_clock_dates_replayed_frames_by_arrival():
    c = CaptureClock()
    c.pushed(1_000_000_000, 100.0)                # pushed at running time 1 s, arrived at t=100
    c.pushed(1_010_000_000, 100.1)
    assert c.capture_ts(1_000_100_000, 999.0) == 100.0   # stamped just after the push
    assert c.capture_ts(1_010_000_000, 999.0) == 100.1
    assert c.capture_ts(5, 999.0) == 999.0               # unknown: fall back to wall time
    c.pushed(1_000, 200.0)                         # new slot session: running time restarted
    assert c.capture_ts(1_000, 999.0) == 200.0
