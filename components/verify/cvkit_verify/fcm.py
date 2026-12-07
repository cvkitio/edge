"""Push to the viewer app through Firebase Cloud Messaging (HTTP v1).

Devices register from the app (Settings > Enable notifications) through cvkit-console, which keeps them in NATS KV
``cvkit_push`` (one key per device: sha1 of its registration id). cvkit-verify reads that bucket and sends every alert
to every device; the console sends test notifications.

Credentials: FIREBASE_SERVICE_ACCOUNT holds the service account JSON of the Firebase project (1Password Automation
``cvkit-firebase-admin``, put into the k8s Secret by deploy.sh). Without it this sink is off.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading

log = logging.getLogger("cvkit_verify.fcm")
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
BUCKET = "cvkit_push"


def device_key(token: str) -> str:
    return hashlib.sha1(token.encode()).hexdigest()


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
