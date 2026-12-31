"""Battery cameras (mode = "wake"): the wake scheduler, its heartbeat states, config parsing and the MQTT listener."""

import asyncio
import logging
import struct

import pytest

from cvkit_detect import config, wake
from cvkit_detect.wake import ASLEEP, AWAKE, UNREACHABLE, WAKING, WakeScheduler


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def sched(clock, **kw):
    args = dict(every=600, seconds=6, on_motion=True, min_gap=30, timeout=20, clock=clock)
    args.update(kw)
    return WakeScheduler(**args)


def run_wake(s, clock, frames=True, error=""):
    """One whole wake: start, (first frame), window, finish."""
    reason = s.due()
    assert reason, "expected a wake to be due"
    assert s.start(reason)
    if frames:
        clock.advance(2)            # the camera wakes and the bridge connects
        s.first_frame()
        clock.advance(s.seconds)
    else:
        clock.advance(s.timeout)
    assert s.window_over()
    s.finish(error)
    return reason


# -- schedule -------------------------------------------------------------------------

def test_first_look_soon_after_start_then_every_interval():
    c = Clock()
    s = sched(c)
    assert s.state == ASLEEP and s.due() == ""
    c.advance(15)
    assert run_wake(s, c) == "schedule"
    assert s.state == ASLEEP and s.wakes == 1 and s.failures == 0
    end = c()
    c.advance(599)
    assert s.due() == ""
    assert s.seconds_until_due() == pytest.approx(1)
    c.advance(1)
    assert s.due() == "schedule" and s.next_wake == pytest.approx(end + 600)


def test_window_runs_from_the_first_frame_not_from_opening_the_stream():
    c = Clock()
    s = sched(c, seconds=6)
    c.advance(15)
    s.start("schedule")
    c.advance(5)                      # slow to wake: still inside the 20 s timeout
    assert s.state == WAKING and not s.window_over()
    s.first_frame()
    assert s.state == AWAKE
    c.advance(5.9)
    assert not s.window_over()
    c.advance(0.2)
    assert s.window_over()


# -- motion trigger and overlap ----------------------------------------------------------

def test_motion_wakes_at_once_when_the_gap_has_passed():
    c = Clock()
    s = sched(c)
    c.advance(5)
    assert s.motion() is True
    assert s.due() == "motion"
    assert run_wake(s, c) == "motion"
    assert s.last_reason == "motion" and s.pending == ""
    st = s.status()
    assert st["last_reason"] == "motion" and st["motion_events"] == 1


def test_motion_is_ignored_when_wake_on_motion_is_off_but_requests_still_work():
    c = Clock()
    s = sched(c, on_motion=False)
    assert s.motion() is False and s.due() == ""
    assert s.motion_events == 1                 # still counted, for the heartbeat
    assert s.request() is True and s.due() == "request"


def test_no_overlapping_wakes():
    c = Clock()
    s = sched(c)
    c.advance(15)
    assert s.start("schedule")
    assert s.start("motion") is False           # a second start while waking is refused
    assert s.motion() is False                  # motion while waking: the frames are on their way
    assert s.request() is False
    assert s.due() == ""                        # nothing is due while a wake is open
    s.first_frame()
    assert s.start("schedule") is False and s.due() == ""
    c.advance(6)
    s.finish()
    assert s.state == ASLEEP and s.pending == ""


def test_motion_right_after_a_wake_waits_for_the_min_gap_then_wakes_once():
    c = Clock()
    s = sched(c, min_gap=30)
    c.advance(15)
    run_wake(s, c)
    c.advance(10)
    assert s.motion() and s.motion()            # a burst of alerts...
    assert s.due() == ""
    assert s.seconds_until_due() == pytest.approx(20)
    c.advance(20)
    assert run_wake(s, c) == "motion"           # ...is one wake
    assert s.due() == "" and s.pending == ""


# -- failures and backoff ------------------------------------------------------------------

def test_failed_wakes_back_off_and_mark_the_camera_unreachable():
    c = Clock()
    s = sched(c, every=600)
    c.advance(15)
    gaps = []
    for _ in range(5):
        run_wake(s, c, frames=False)
        gaps.append(round(s.next_wake - c()))
        c.t = s.next_wake
    assert gaps == [600, 1200, 2400, 3600, 3600]   # doubles per failure, capped at an hour
    assert s.failures == 5 and s.state == UNREACHABLE
    assert "no picture" in s.last_error
    run_wake(s, c, frames=True)                     # it answers again: back to the normal schedule
    assert s.failures == 0 and s.state == ASLEEP and s.last_error == ""
    assert s.next_wake - c() == pytest.approx(600)


def test_a_stream_error_counts_as_a_failure_but_frames_still_count_as_a_look():
    c = Clock()
    s = sched(c)
    c.advance(15)
    run_wake(s, c, frames=True, error="connection reset")
    assert s.failures == 1 and s.last_error == "connection reset"
    assert s.wakes == 1 and s.last_wake > 0
    assert s.state == ASLEEP                        # one failure is not "unreachable"


def test_unreachable_camera_still_wakes_on_its_own_motion():
    c = Clock()
    s = sched(c)
    c.advance(15)
    for _ in range(3):
        run_wake(s, c, frames=False)
        c.t = s.next_wake
    assert s.state == UNREACHABLE
    c.advance(-c.t + s.last_end + 31)
    assert s.motion() and s.due() == "motion"


def test_backoff_never_shorter_than_the_interval_for_long_intervals():
    c = Clock()
    s = sched(c, every=7200)
    s.failures = 3
    assert s.backoff() == 7200                   # the cap is max(interval, 1 h): never sooner than the schedule


# -- heartbeat states ------------------------------------------------------------------------

def test_heartbeat_states_through_a_wake():
    c = Clock()
    s = sched(c)
    st = s.status()
    assert st["state"] == "asleep" and st["last_wake"] is None and st["next_wake"] == pytest.approx(c() + 15)
    c.advance(15)
    s.start("schedule")
    assert s.status()["state"] == "waking" and s.status()["next_wake"] is None
    s.first_frame()
    assert s.status()["state"] == "awake"
    started = s.started
    c.advance(6)
    s.finish()
    st = s.status()
    assert st["state"] == "asleep" and st["last_wake"] == pytest.approx(started)
    assert st["next_wake"] == pytest.approx(c() + 600) and st["wakes"] == 1 and st["failures"] == 0
    assert set(st) >= {"every_s", "seconds", "on_motion", "last_reason", "pending", "motion_events"}


# -- config ------------------------------------------------------------------------------------

BASE = '''
site = "home"
[model]
backend = "onnx"
onnx_model = "m.onnx"
'''


def test_config_defaults_always_and_wake_block(tmp_path, monkeypatch):
    monkeypatch.setenv("MQTT_PASS", "s3cret/@")
    p = tmp_path / "detect.toml"
    p.write_text(BASE + '''
[mqtt]
url = "mqtt://neolink-mqtt:1883"
username = "cvkit"
password = "${MQTT_PASS}"
[[camera]]
name = "porch"
url = "/tmp/a.mp4"
[[camera]]
name = "gate"
url = "rtsp://192.168.1.20:8554/gate/subStream"
mode = "wake"
[[camera]]
name = "shed"
url = "rtsp://192.168.1.20:8554/shed/subStream"
mode = "wake"
wake_every = 900
wake_seconds = 8
wake_on_motion = false
motion_topic = "cams/shed/pir"
''')
    cfg = config.load(p)
    cams = {c.name: c for c in cfg.cameras}
    assert cams["porch"].mode == "always" and not cams["porch"].wakes
    g = cams["gate"]
    assert g.wakes and g.wake_every == config.WAKE_EVERY_S == 600 and g.wake_seconds == 6 and g.wake_on_motion
    assert g.motion_topic == "neolink/gate/status/motion" and g.wake_min_gap == 30 and g.wake_timeout == 20
    s = cams["shed"]
    assert s.wake_every == 900 and s.wake_seconds == 8 and not s.wake_on_motion and s.motion_topic == "cams/shed/pir"
    assert cfg.mqtt.url == "mqtt://neolink-mqtt:1883" and cfg.mqtt.username == "cvkit"
    assert cfg.mqtt.password == "s3cret/@"      # from the environment, not the file


def test_battery_example_config_loads(tmp_path, monkeypatch):
    """examples/battery/detect.toml.example is valid, and the bridge login comes from the environment."""
    from pathlib import Path
    monkeypatch.setenv("CAMERA_BRIDGE_USER", "cvkit")
    monkeypatch.setenv("CAMERA_BRIDGE_PASS", "p@ss/word")
    example = (Path(__file__).parents[1] / "examples" / "battery" / "detect.toml.example").read_text()
    p = tmp_path / "detect.toml"
    p.write_text(BASE + example)
    cfg = config.load(p)
    cam = cfg.cameras[0]
    assert cam.wakes and cam.wake_every == 600 and cam.wake_seconds == 6 and cam.wake_on_motion
    assert cam.url == "rtsp://cvkit:p%40ss%2Fword@127.0.0.1:8554/gate/subStream"
    assert cam.motion_topic == "neolink/gate/status/motion" and cfg.mqtt.url == "mqtt://127.0.0.1:1883"


def test_config_rejects_bad_wake_settings(tmp_path):
    for block, msg in (('mode = "sleepy"', "mode must be"), ('mode = "wake"\nwake_every = 30', "at least 60"),
                       ('mode = "wake"\nwake_seconds = 120', "between 2 and 60"),
                       ('mode = "wake"\nwake_timeout = 1', "wake_timeout")):
        p = tmp_path / "detect.toml"
        p.write_text(BASE + f'[[camera]]\nname = "gate"\nurl = "rtsp://192.168.1.20:8554/gate"\n{block}\n')
        with pytest.raises((ValueError, TypeError), match=msg):
            config.load(p)


def test_config_warns_for_one_minute_and_for_motion_without_mqtt(tmp_path, caplog):
    p = tmp_path / "detect.toml"
    p.write_text(BASE + '[[camera]]\nname = "gate"\nurl = "rtsp://192.168.1.20:8554/gate"\nmode = "wake"\nwake_every = 60\n')
    with caplog.at_level(logging.WARNING):
        cfg = config.load(p)
    assert cfg.cameras[0].wake_every == 60      # allowed...
    text = caplog.text
    assert "drains" in text                     # ...but warned about
    assert "needs an [mqtt] section" in text and cfg.mqtt is None


def test_mqtt_url_must_be_plain_mqtt():
    with pytest.raises(ValueError, match="mqtt://"):
        wake.MQTTConfig(url="http://broker:1883")


# -- MQTT ------------------------------------------------------------------------------------------

def test_topic_matching_and_motion_payloads():
    assert wake.topic_matches("neolink/gate/status/motion", "neolink/gate/status/motion")
    assert wake.topic_matches("neolink/+/status/motion", "neolink/shed/status/motion")
    assert wake.topic_matches("neolink/#", "neolink/shed/status/motion")
    assert not wake.topic_matches("neolink/gate/status/motion", "neolink/gate/status/battery_level")
    assert not wake.topic_matches("neolink/gate/status", "neolink/gate/status/motion")
    assert wake.is_motion(b"on") and wake.is_motion(b" ON\n") and not wake.is_motion(b"off")
    assert wake.is_motion(b'{"occupancy": true, "battery": 90}') and not wake.is_motion(b'{"occupancy": false}')
    assert wake.is_motion(b'{"motion": "ON"}') and not wake.is_motion(b"{bad json")


def test_connect_packet_layout():
    pkt = wake.connect_packet("cvkit", "u", "p", 30)
    assert pkt[0] == 0x10 and pkt[1] == len(pkt) - 2
    assert pkt[2:8] == b"\x00\x04MQTT" and pkt[8] == 4 and pkt[9] == 0xC2   # user + password + clean session
    assert struct.unpack("!H", pkt[10:12])[0] == 30
    assert wake._remaining(321) == bytes([0xC1, 0x02])


def test_subscriber_against_a_tiny_broker():
    """A fake broker accepts the connection, checks the SUBSCRIBE and sends PUBLISH packets (QoS 0 and 1)."""
    got, seen = [], {}

    async def main():
        done = asyncio.Event()

        async def broker(reader, writer):
            head, body = await wake._read_packet(reader)
            seen["connect"] = (head, body)
            writer.write(b"\x20\x02\x00\x00")                     # CONNACK accepted
            head, body = await wake._read_packet(reader)
            seen["subscribe"] = (head, body)
            writer.write(b"\x90\x03" + body[:2] + b"\x00")         # SUBACK

            def publish(topic, payload, qos=0, retain=False):
                t = topic.encode()
                var = struct.pack("!H", len(t)) + t + (b"\x00\x07" if qos else b"")
                writer.write(bytes([0x30 | (qos << 1) | int(retain)]) + wake._remaining(len(var) + len(payload))
                             + var + payload)
            publish("neolink/gate/status/motion", b"on", retain=True)   # replayed state on subscribe: ignored
            publish("neolink/gate/status/motion", b"on")
            publish("neolink/gate/status/motion", b"off", qos=1)
            await writer.drain()
            head, body = await wake._read_packet(reader)            # the PUBACK for the QoS 1 message
            seen["puback"] = (head, body)
            done.set()

        srv = await asyncio.start_server(broker, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        cfg = wake.MQTTConfig(url=f"mqtt://user:pa%40ss@127.0.0.1:{port}")
        sub = wake.MQTTSubscriber(cfg, ["neolink/gate/status/motion"], lambda t, p: got.append((t, p)))
        task = asyncio.create_task(sub.run())
        await asyncio.wait_for(done.wait(), 5)
        assert sub.connected
        task.cancel()
        srv.close()

    asyncio.run(main())
    assert got == [("neolink/gate/status/motion", b"on"), ("neolink/gate/status/motion", b"off")]
    head, body = seen["connect"]
    assert head == 0x10 and b"user" in body and b"pa@ss" in body       # URL-decoded credentials
    head, body = seen["subscribe"]
    assert head == 0x82 and b"neolink/gate/status/motion" in body
    assert seen["puback"] == (0x40, b"\x00\x07")
