from cvkit_detect.events import Detection, EventPolicy, EventTracker

BOX = (0.1, 0.1, 0.3, 0.5)


def det(tid=1, label="person", conf=0.8):
    return Detection(tid, label, conf, BOX)


def test_start_needs_min_frames_and_end_after_lost():
    tr = EventTracker(EventPolicy(min_frames=3, lost_after_s=2.0, min_move=0))
    assert tr.update(0.0, [det()]) == []
    assert tr.update(0.1, [det()]) == []
    (start,) = tr.update(0.2, [det(conf=0.9)])
    assert start.kind == "start" and start.want_snapshot and start.frames == 3
    assert tr.update(0.3, [det()]) == []  # no duplicate start
    assert tr.update(2.0, []) == []  # not lost yet
    (end,) = tr.update(2.5, [])
    assert end.kind == "end" and end.event_id == start.event_id
    assert end.max_confidence == 0.9 and round(end.last_seen - end.first_seen, 3) == 0.3


def test_ignores_uninteresting_labels_and_low_confidence():
    tr = EventTracker(EventPolicy(min_frames=1, min_move=0))
    assert tr.update(0.0, [det(label="chair"), det(tid=2, conf=0.2)]) == []


def test_short_blip_never_emits():
    tr = EventTracker(EventPolicy(min_frames=5, lost_after_s=1.0, min_move=0))
    tr.update(0.0, [det()])
    tr.update(0.1, [det()])
    assert tr.update(5.0, []) == []


def test_reused_track_id_with_new_label_ends_old_event():
    tr = EventTracker(EventPolicy(min_frames=1, min_move=0))
    (s1,) = tr.update(0.0, [det(label="person")])
    evs = tr.update(0.1, [det(label="dog")])
    assert [e.kind for e in evs] == ["end", "start"]
    assert evs[0].event_id == s1.event_id and evs[1].label == "dog"


def test_flush_ends_open_events_and_payload_shape():
    tr = EventTracker(EventPolicy(min_frames=1, min_move=0))
    (s,) = tr.update(1700000000.0, [det()])
    (e,) = tr.flush()
    d = e.to_dict(site="home", camera="drive", edge="cvkit-edge-01", model="yolov8s_h8l")
    assert d["schema"] == "cvkit.detect.v1" and d["kind"] == "end" and d["event_id"] == s.event_id
    assert d["ts"].endswith("+00:00") and d["bbox"] == list(BOX)


def moved(tid, x, label="person", conf=0.8):
    return Detection(tid, label, conf, (x, 0.1, x + 0.2, 0.5))


def test_static_object_never_starts_an_event():
    # A fire extinguisher detected as a person for a minute, box jittering a little.
    tr = EventTracker(EventPolicy(min_frames=3, min_move=0.02))
    for i in range(600):
        assert tr.update(i * 0.1, [moved(1, 0.4 + 0.002 * (i % 3))]) == []
    assert not tr.moving(60.0)


def test_moving_object_starts_once_it_has_moved():
    tr = EventTracker(EventPolicy(min_frames=3, min_move=0.02))
    evs = []
    for i in range(10):
        evs += tr.update(i * 0.1, [moved(1, 0.1 + 0.006 * i)])  # walks 0.006/frame
    (start,) = evs
    assert start.kind == "start" and start.frames == 5  # 0.02 reached on the 5th frame
    assert tr.moving(1.0)


def test_parked_object_stops_counting_as_moving():
    tr = EventTracker(EventPolicy(min_frames=1, min_move=0.02, move_window_s=2.0))
    for i in range(20):  # drives in
        tr.update(i * 0.1, [moved(1, 0.1 + 0.02 * i)])
    for i in range(20, 60):  # parks
        tr.update(i * 0.1, [moved(1, 0.48)])
    assert tr.moving(3.0) and not tr.moving(5.9)


def _jitter_track(tr, tid, t0, label="truck", n=20, box=(0.11, 0.19, 0.35, 0.52), dy=0.03):
    """A still object whose box jitters by dy (enough to pass min_move) for n frames from t0."""
    out = []
    for i in range(n):
        b = (box[0], box[1] + (dy if i % 2 else 0), box[2], box[3] + (dy if i % 2 else 0))
        out += tr.update(t0 + i * 0.1, [Detection(tid, label, 0.6, b)])
    return out


def test_still_object_with_new_track_id_is_not_reported_again():
    tr = EventTracker(EventPolicy(min_frames=3, lost_after_s=1.0))
    first = _jitter_track(tr, 1, 0.0)
    assert [e.kind for e in first] == ["start"]
    assert [e.kind for e in tr.update(5.0, [])] == ["end"]
    # minutes later the slot comes back with a fresh tracker id: same crates, same place
    again = _jitter_track(tr, 7, 300.0, label="car")   # car/truck are one family
    assert again == [] and not tr.moving(302.0)
    tr.update(310.0, [])
    # after the memory window it would count again
    late = _jitter_track(tr, 9, 300.0 + 5 * 3600)
    assert [e.kind for e in late] == ["start"]


def test_remembered_object_that_drives_off_is_news():
    tr = EventTracker(EventPolicy(min_frames=3, lost_after_s=1.0))
    _jitter_track(tr, 1, 0.0)
    tr.update(5.0, [])
    evs = []
    for i in range(20):   # same spot, then moves 0.3 across the frame
        x = 0.11 + min(0.3, i * 0.03)
        evs += tr.update(100 + i * 0.1, [Detection(4, "truck", 0.7, (x, 0.19, x + 0.24, 0.52))])
    assert [e.kind for e in evs] == ["start"]


def test_different_object_elsewhere_still_reports():
    tr = EventTracker(EventPolicy(min_frames=3, lost_after_s=1.0))
    _jitter_track(tr, 1, 0.0)
    tr.update(5.0, [])
    other = _jitter_track(tr, 2, 50.0, box=(0.6, 0.6, 0.8, 0.9))
    assert [e.kind for e in other] == ["start"]


def test_take_improved_reports_new_best_confidence_once():
    tr = EventTracker(EventPolicy(min_frames=1, min_move=0))
    (start,) = tr.update(0.0, [det(conf=0.6)])
    assert tr.take_improved() == [start.event_id]
    tr.update(0.1, [det(conf=0.5)])
    assert tr.take_improved() == []
    tr.update(0.2, [det(conf=0.9)])
    assert tr.take_improved() == [start.event_id]
