"""Push to the viewer app through Firebase Cloud Messaging (HTTP v1).

Devices register from the app (Settings > Enable notifications) through cvkit-console, which keeps them in NATS KV
``cvkit_push`` (one key per device: sha1 of its registration id). cvkit-verify reads that bucket and sends every alert
to every device; the console sends test notifications.

Each device can say what it wants (``prefs`` in its KV entry, set from the app through the console):

  {"sites": ["site-a"],            # [] or missing: every site
   "cameras": ["site-a/gate"],     # "site/camera"; [] or missing: every camera
   "kinds": ["person", "vehicle"], # person | vehicle | bicycle | animal; [] or missing: every kind
   "rules": ["delivery van"],      # alert rule names; [] or missing: every rule
   "confirmed_only": false,        # true: only alerts the vision model confirmed (not edge-only / unverified)
   "quiet": {"start": "22:00", "end": "07:00", "tz": "Europe/London"},   # no alerts in this window (wraps midnight)
   "mute_until": 1796950000}       # epoch seconds: nothing until then

The sender applies them (``wants``), so a device that doesn't want an alert is never woken. A device without
``prefs`` (an older app) gets every alert, as before.

Credentials: FIREBASE_SERVICE_ACCOUNT holds the service account JSON of the Firebase project (1Password Automation
``cvkit-firebase-admin``, put into the k8s Secret by deploy.sh). Without it this sink is off.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
import time

log = logging.getLogger("cvkit_verify.fcm")
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
BUCKET = "cvkit_push"


KINDS = ("person", "vehicle", "bicycle", "animal")
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def device_key(token: str) -> str:
    return hashlib.sha1(token.encode()).hexdigest()


def parse_prefs(d) -> dict:
    """Validated notification preferences (see the module doc). Raises ValueError on anything malformed."""
    if not isinstance(d, dict):
        raise ValueError("prefs must be an object")
    out: dict = {}

    def names(k: str, limit: int = 200, pattern: re.Pattern | None = None) -> None:
        v = d.get(k, [])
        if not isinstance(v, list) or len(v) > limit or not all(isinstance(x, str) and 0 < len(x) <= 200 for x in v):
            raise ValueError(f"prefs.{k} must be a list of names")
        if pattern and not all(pattern.fullmatch(x) for x in v):
            raise ValueError(f"prefs.{k}: bad entry")
        out[k] = list(dict.fromkeys(v))

    names("sites")
    names("cameras", 500, re.compile(r"[^/\s]+/[^/\s]+"))
    names("rules")
    names("kinds")
    if any(k not in KINDS for k in out["kinds"]):
        raise ValueError(f"prefs.kinds: one or more of {', '.join(KINDS)}")
    out["confirmed_only"] = bool(d.get("confirmed_only", False))
    q = d.get("quiet")
    if q:
        if not isinstance(q, dict) or not _HHMM.fullmatch(str(q.get("start", ""))) or not _HHMM.fullmatch(str(q.get("end", ""))):
            raise ValueError('prefs.quiet: {"start": "HH:MM", "end": "HH:MM", "tz": "Area/City"}')
        tz = str(q.get("tz") or "UTC")
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001  unknown or malformed zone name
            raise ValueError(f"prefs.quiet.tz: unknown time zone {tz!r}") from None
        out["quiet"] = {"start": q["start"], "end": q["end"], "tz": tz}
    else:
        out["quiet"] = None
    m = d.get("mute_until")
    if m is not None and (not isinstance(m, (int, float)) or isinstance(m, bool) or m < 0):
        raise ValueError("prefs.mute_until must be epoch seconds or null")
    out["mute_until"] = float(m) if m else None
    return out


def _in_window(now: dt.datetime, start: str, end: str) -> bool:
    hm = now.strftime("%H:%M")
    return start <= hm < end if start <= end else (hm >= start or hm < end)


def wants(prefs: dict | None, alert: dict, now: float | None = None) -> bool:
    """Whether a device with these preferences gets this alert (``cvkit.alert.v1``: site, cameras, label, rule,
    status). No preferences: every alert."""
    if not prefs:
        return True
    t = time.time() if now is None else now
    if prefs.get("mute_until") and t < float(prefs["mute_until"]):
        return False
    q = prefs.get("quiet")
    if q:
        from zoneinfo import ZoneInfo
        try:
            local = dt.datetime.fromtimestamp(t, ZoneInfo(q.get("tz") or "UTC"))
        except Exception:  # noqa: BLE001  a zone this host doesn't know: treat as UTC rather than drop alerts
            local = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        if _in_window(local, q["start"], q["end"]):
            return False
    site = alert.get("site", "")
    if prefs.get("sites") and site not in prefs["sites"]:
        return False
    if prefs.get("cameras") and not any(f"{site}/{c}" in prefs["cameras"] for c in alert.get("cameras") or []):
        return False
    if prefs.get("kinds") and alert.get("label") not in prefs["kinds"]:
        return False
    if prefs.get("rules") and alert.get("rule") not in prefs["rules"]:
        return False
    if prefs.get("confirmed_only") and alert.get("status") != "verified":
        return False
    return True


def why(alert: dict) -> str:
    """One line on the notification saying why it came: "rule: delivery van · Parking"."""
    cams = ", ".join(alert.get("camera_names") or alert.get("cameras") or [])
    return " · ".join(x for x in (f"rule: {alert['rule']}" if alert.get("rule") else "", cams) if x)


class FCM:
    """One authorised session per process; ``send`` never raises."""

    def __init__(self, sa_json: str):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        info = json.loads(sa_json)
        self.project = info["project_id"]
        creds = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
        self.session = AuthorizedSession(creds)
        self.lock = threading.Lock()   # AuthorizedSession refreshes its token; keep that single-threaded

    @classmethod
    def from_env(cls) -> "FCM | None":
        raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
        if not raw:
            return None
        try:
            return cls(raw)
        except Exception as ex:  # noqa: BLE001  bad secret: log the kind, never the value
            log.error("FIREBASE_SERVICE_ACCOUNT unusable: %s", type(ex).__name__)
            return None

    @staticmethod
    def message(token: str, title: str, body: str, data: dict | None = None, link: str = "") -> dict:
        data = {k: str(v) for k, v in (data or {}).items() if v is not None}
        msg = {"token": token, "notification": {"title": title[:200], "body": body[:900]}, "data": data,
               "android": {"priority": "high", "notification": {"channel_id": "alerts", "tag": data.get("event_id", "")}},
               "apns": {"headers": {"apns-priority": "10"}, "payload": {"aps": {"sound": "default"}}},
               "webpush": {"headers": {"Urgency": "high"}}}
        if link:
            msg["webpush"]["fcm_options"] = {"link": link}
        return {"message": msg}

    def send(self, token: str, title: str, body: str, data: dict | None = None, link: str = "") -> tuple[bool, str]:
        """Returns (ok, error). error is "unregistered" when the device is gone and should be forgotten."""
        url = f"https://fcm.googleapis.com/v1/projects/{self.project}/messages:send"
        try:
            with self.lock:
                r = self.session.post(url, json=self.message(token, title, body, data, link), timeout=15)
        except Exception as ex:  # noqa: BLE001
            return False, type(ex).__name__
        if r.ok:
            return True, ""
        text = r.text[:300]
        if r.status_code == 404 or "UNREGISTERED" in text:
            return False, "unregistered"
        return False, f"HTTP {r.status_code}: {text}"
