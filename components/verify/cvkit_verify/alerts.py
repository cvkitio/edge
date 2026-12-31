"""Alert rules and sinks.

Every alert is published to NATS (``alerts.<site>.<camera>``, stored in the hub's VERIFIED stream), so
anything can subscribe. On top of that, optional push sinks, each enabled by its environment variables:

  Telegram   TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID    photo with a caption
  Webhook    ALERT_WEBHOOK_URL                         JSON POST (Slack/Teams/ntfy-style receivers)
  ntfy       NTFY_URL (e.g. https://ntfy.sh/<topic>)   photo attachment with a title
  App push   FIREBASE_SERVICE_ACCOUNT                  FCM to every device registered in KV cvkit_push that wants
                                                       the alert (its notification settings, fcm.wants);
             APP_URL (e.g. https://<console>/app) makes a tap open the event

Rules decide which verified detections become alerts (config [[alert]] tables):

  [[alert]]
  name = "person after hours"
  labels = ["person"]                 # verifier families: person, vehicle, bicycle, animal
  cameras = ["*"]                     # names or fnmatch patterns
  hours = "18:00-06:30"               # local time window, optional (wraps midnight)
  min_confidence = 0.6                # verifier confidence
  cooldown_s = 300                    # per rule and camera group
  watch_for = "a possum"              # optional: what the vision model must also see, in plain words
  rearm_s = 1800                      # with watch_for: alert when it *arrives*, i.e. only if this camera hasn't
                                      # matched the phrase for this long (a parked delivery van alerts once)
  subjects = ["Bella", "Max"]         # optional: only when it's one of these known subjects (subjects.py)
  unknown_only = true                 # optional: only when it's NOT a known subject (a stranger, someone else's dog)

Known subjects with ``ignore`` set (subjects.py: "my car", a neighbour's car parked every day, staff) never alert,
except on a rule that names them in ``subjects``. The verified event then says why it didn't alert
(``suppressed``), so the console can show "Matched: Our car, not alerted".

``watch_for``, ``subjects`` and ``unknown_only`` need the cloud check: the vision model answers them in the same
call that verifies the detection, so a rule with them never fires on a Hailo-only or unverified event.
  include_others = false              # also match when the model saw a watched family elsewhere in the frame
                                      # (verdict.others, e.g. dogs beside the person the detector boxed)

The config rules seed NATS KV ``cvkit_verify.rules`` (JSON list) the first time the service starts; after
that the KV copy is the one in force, and cvkit-console edits it. The service reloads it every minute.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
import logging
import os
import time
from dataclasses import dataclass, field

import requests

from . import fcm as fcm_

log = logging.getLogger("cvkit_verify.alerts")

FAMILIES = ("person", "vehicle", "bicycle", "animal")   # the labels the verifier returns (vision.FAMILY)


def parse_rules(raw: bytes | str) -> list["Rule"]:
    """Rules from their KV/JSON form. Raises ValueError on anything invalid, so a bad edit is never half applied."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("rules must be a JSON list")
    rules = [Rule.from_dict(d) for d in data]
    names = [r.name for r in rules]
    if len(set(names)) != len(names):
        raise ValueError("rule names must be unique")
    return rules


def dump_rules(rules: list["Rule"]) -> bytes:
    return json.dumps([r.to_dict() for r in rules], indent=1).encode()


PLURAL = {"person": "people", "vehicle": "vehicles", "bicycle": "bicycles", "animal": "animals"}


def summarise(parts: list[tuple[str, str | None, str]]) -> str:
    """What an alert is about, from its boxes' (family, known subject or None, detail): "2 people and a white van".

    Known subjects by name; otherwise one box of a family by its detail (or family), several by count. One box reads
    as before ("white van"); with more, single things get an article."""
    named = list(dict.fromkeys(s for _, s, _ in parts if s))
    fams: dict[str, list[str]] = {}
    for f, s, d in parts:
        if not s:
            fams.setdefault(f, []).append(d or "")
    out = named + [(ds[0] or f) if len(ds) == 1 else f"{len(ds)} {PLURAL.get(f, f + 's')}" for f, ds in fams.items()]
    if len(out) > 1 or len(parts) > 1:
        out = [x if (x in named or x[:1].isdigit()) else ("an " if x[:1].lower() in "aeiou" else "a ") + x
               for x in out]
    if not out:
        return ""
    return out[0] if len(out) == 1 else ", ".join(out[:-1]) + " and " + out[-1]


@dataclass
class Rule:
    name: str = "detection"
    labels: list[str] = field(default_factory=lambda: ["person"])
    cameras: list[str] = field(default_factory=lambda: ["*"])
    hours: str = ""
    min_confidence: float = 0.0
    cooldown_s: float = 300.0
    unverified: bool = True       # also alert when verification was impossible (budget, API down)
    enabled: bool = True
    watch_for: str = ""           # plain-words condition the vision model checks ("a forest raven")
    subjects: list[str] = field(default_factory=list)   # only these known subjects
    unknown_only: bool = False    # only when it isn't any known subject
    include_others: bool = False  # also match on families the model saw elsewhere in the frame (verified only)
    rearm_s: float = 1800.0       # watch_for rules: quiet time on a camera before the phrase counts as arriving again

    @property
    def needs_model(self) -> bool:
        """The rule asks something only the cloud check can answer."""
        return bool(self.watch_for or self.subjects or self.unknown_only)

    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        """Build a rule from untrusted input (the console, KV); raises ValueError when it doesn't make sense."""
        r = cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})
        r.name = str(r.name).strip()[:80]
        if not r.name:
            raise ValueError("a rule needs a name")
        r.labels = [str(x).strip().lower() for x in r.labels if str(x).strip()]
        bad = [x for x in r.labels if x not in FAMILIES]
        if not r.labels or bad:
            raise ValueError(f"labels must be some of {', '.join(FAMILIES)}")
        r.cameras = [str(x).strip() for x in r.cameras if str(x).strip()] or ["*"]
        r.hours = str(r.hours or "").strip()
        if r.hours:
            try:
                a, b = (dt.time.fromisoformat(x.strip()) for x in r.hours.split("-"))
            except ValueError:
                raise ValueError("hours must look like 18:00-06:30") from None
        r.min_confidence = min(1.0, max(0.0, float(r.min_confidence)))
        r.cooldown_s = max(0.0, float(r.cooldown_s))
        r.unverified, r.enabled, r.include_others = bool(r.unverified), bool(r.enabled), bool(r.include_others)
        r.watch_for = " ".join(str(r.watch_for or "").split())[:200]
        r.subjects = [" ".join(str(x).split())[:60] for x in (r.subjects or []) if str(x).strip()]
        r.unknown_only = bool(r.unknown_only)
        r.rearm_s = max(0.0, float(r.rearm_s))
        if r.subjects and r.unknown_only:
            raise ValueError("a rule can name subjects or be for unknown ones only, not both")
        return r

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    def in_hours(self, now: dt.datetime) -> bool:
        if not self.hours:
            return True
        a, b = (dt.time.fromisoformat(x.strip()) for x in self.hours.split("-"))
        t = now.time()
        return a <= t < b if a <= b else (t >= a or t < b)

    def applies(self, camera: str, label: str, others: dict | None = None, verified: bool = False) -> bool:
        """Could this rule fire for this camera and family (before asking the model anything)? With
        ``include_others``, a watched family the model saw elsewhere in the frame counts too (verified only)."""
        seen = label in self.labels or (self.include_others and verified and bool(others)
                                        and any((others.get(f) or 0) > 0 for f in self.labels))
        return self.enabled and seen and any(fnmatch.fnmatch(camera, p) for p in self.cameras)

    def matches(self, camera: str, label: str, confidence: float, verified: bool, now: dt.datetime,
                answers: dict | None = None, subject: str | None = None, checked: bool | None = None,
                others: dict | None = None) -> bool:
        """``answers``: rule name -> did the model see ``watch_for``; ``subject``: the known subject it named (or
        None); ``checked``: the model answered (defaults to ``verified``); ``others``: what else it saw."""
        if not self.enabled or (not verified and not self.unverified):
            return False
        if self.needs_model:
            if not (verified if checked is None else checked):
                return False
            if self.watch_for and not (answers or {}).get(self.name):
                return False
            low = (subject or "").lower()
            if self.subjects and low not in {s.lower() for s in self.subjects}:
                return False
            if self.unknown_only and low:
                return False
        return (self.applies(camera, label, others, verified) and (not verified or confidence >= self.min_confidence)
                and self.in_hours(now))


class Alerter:
    def __init__(self, rules: list[Rule], tz: str = ""):
        self.rules = rules
        self.tz = dt.timezone.utc
        if tz:
            from zoneinfo import ZoneInfo
            self.tz = ZoneInfo(tz)
        self.last: dict[tuple[str, str], float] = {}     # (rule, camera group) -> last alert
        self.seen: dict[tuple[str, str], float] = {}     # (watch rule, site.camera) -> last time its phrase matched
        self.sent = 0
        self.session = requests.Session()
        self.fcm = None                       # fcm.FCM, set by the service when FIREBASE_SERVICE_ACCOUNT is there
        self.devices: dict[str, dict] = {}    # KV cvkit_push key -> {"token", "platform", "name", ...}
        self.gone: set[str] = set()           # device keys FCM called unregistered; the service deletes them

    def due(self, camera: str, group: str, label: str, confidence: float, verified: bool,
            answers: dict | None = None, subject: str | None = None, checked: bool | None = None,
            others: dict | None = None) -> Rule | None:
        return self.decide(camera, group, label, confidence, verified, answers, subject, checked, others=others)[0]

    def decide(self, camera: str, group: str, label: str, confidence: float, verified: bool,
               answers: dict | None = None, subject: str | None = None, checked: bool | None = None,
               site: str = "", ignored: set[str] | frozenset = frozenset(),
               others: dict | None = None) -> tuple[Rule | None, dict | None]:
        """The rule that alerts now, or None and why not: ``{"by": "subject" | "seen" | "cooldown", "rule", ...}``
        (None when no rule matched at all). ``ignored``: lower-case names of the site's don't-alert subjects."""
        fired, whys = self.decide_many(group, [{"camera": camera, "label": label, "confidence": confidence,
                                                "verified": verified, "answers": answers, "subject": subject,
                                                "checked": checked, "others": others}], site, ignored)
        return (fired[0][0], None) if fired else (None, whys[0])

    def decide_many(self, group: str, items: list[dict], site: str = "",
                    ignored: set[str] | frozenset = frozenset()) -> tuple[list[tuple[Rule, list[int]]], list[dict | None]]:
        """Rules for every box of one check at once: ``[(rule, [item index, ...])]`` in the order they fired, and per
        item why it didn't alert (as ``decide``; None when it alerted or no rule matched).

        ``items``: {"camera", "label", "confidence", "verified", "answers", "subject", "checked", "others"}, or
        {"skip": True} for a box that was rejected. Each box alerts on the first rule that fires for it (as one event
        did before); a rule fires at most once per call and its alert covers every box that matched it, so one window
        never sends two alerts for the same rule. Watch phrases count as "arriving" against what was seen before this
        call, so two vans in one window don't hold each other back."""
        now = dt.datetime.now(self.tz)
        t = time.time()
        before = dict(self.seen)
        fired: dict[str, list[int]] = {}
        order: list[Rule] = []
        whys: list[dict | None] = []
        for i, it in enumerate(items):
            why = None
            if it.get("skip"):
                whys.append(None)
                continue
            subject = it.get("subject")
            low = (subject or "").lower()
            for r in self.rules:
                if not r.matches(it["camera"], it["label"], it["confidence"], it["verified"], now, it.get("answers"),
                                 subject, it.get("checked"), it.get("others")):
                    continue
                seen_k = (r.name, f"{site}.{it['camera']}")
                if low and low in ignored and low not in {s.lower() for s in r.subjects}:
                    if r.watch_for:
                        self.seen[seen_k] = t     # it was there: a van that leaves the whitelist later hasn't "arrived"
                    why = why or {"by": "subject", "rule": r.name, "subject": subject}
                    continue
                if r.watch_for:
                    last = before.get(seen_k)
                    self.seen[seen_k] = t         # every match keeps it "still there", so a parked van alerts once
                    if last is not None and t - last < r.rearm_s:
                        why = why or {"by": "seen", "rule": r.name, "since_s": round(t - last)}
                        continue
                if r.name in fired:
                    fired[r.name].append(i)
                    why = None
                    break
                k = (r.name, group)
                if t - self.last.get(k, 0) < r.cooldown_s:
                    why = why or {"by": "cooldown", "rule": r.name}
                    break
                self.last[k] = t
                fired[r.name] = [i]
                order.append(r)
                why = None
                break
            whys.append(why)
        return [(r, fired[r.name]) for r in order], whys

    def push(self, title: str, text: str, jpeg: bytes | None, doc: dict) -> list[str]:
        """Send to every configured sink; returns the ones that worked. Never raises."""
        ok = []
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if tok and chat:
            try:
                base = f"https://api.telegram.org/bot{tok}"
                caption = f"{title}\n{text}"[:1000]
                if jpeg:
                    r = self.session.post(f"{base}/sendPhoto", data={"chat_id": chat, "caption": caption},
                                          files={"photo": ("snapshot.jpg", jpeg, "image/jpeg")}, timeout=20)
                else:
                    r = self.session.post(f"{base}/sendMessage", data={"chat_id": chat, "text": caption}, timeout=20)
                (ok.append("telegram") if r.ok else log.warning("telegram: HTTP %s", r.status_code))
            except requests.RequestException as ex:
                log.warning("telegram: %s", type(ex).__name__)
        url = os.environ.get("ALERT_WEBHOOK_URL")
        if url:
            try:
                r = self.session.post(url, json={"text": f"{title}: {text}", **doc}, timeout=15)
                (ok.append("webhook") if r.ok else log.warning("webhook: HTTP %s", r.status_code))
            except requests.RequestException as ex:
                log.warning("webhook: %s", type(ex).__name__)
        ntfy = os.environ.get("NTFY_URL")
        if ntfy:
            try:
                h = {"Title": title.encode("ascii", "replace").decode(), "Message": text[:400].replace("\n", " "),
                     "Tags": "rotating_light"}
                r = self.session.put(ntfy, data=jpeg or text.encode(), headers={**h, **({"Filename": "snapshot.jpg"} if jpeg else {})},
                                     timeout=20)
                (ok.append("ntfy") if r.ok else log.warning("ntfy: HTTP %s", r.status_code))
            except requests.RequestException as ex:
                log.warning("ntfy: %s", type(ex).__name__)
        if self.fcm and self.devices:
            eid = doc.get("event_id") or ""
            app = os.environ.get("APP_URL", "").rstrip("/")
            link = f"{app}/events/{eid}" if app and eid else (app + "/" if app else "")
            sent, skipped = 0, 0
            reason = fcm_.why(doc)
            body = f"{text}\n{reason}" if reason else text
            for key, dev in list(self.devices.items()):
                if not fcm_.wants(dev.get("prefs"), doc):   # the device's own choice: don't wake it
                    skipped += 1
                    continue
                good, err = self.fcm.send(dev["token"], title, body, {"event_id": eid, "site": doc.get("site"),
                                          "rule": doc.get("rule"), "label": doc.get("label"), "why": reason}, link)
                if good:
                    sent += 1
                elif err == "unregistered":
                    self.gone.add(key)
                else:
                    log.warning("fcm %s: %s", dev.get("name") or key[:8], err)
            if skipped:
                log.info("fcm: %d device(s) don't want this alert (their notification settings)", skipped)
            if sent:
                ok.append("app")
        self.sent += 1
        return ok
