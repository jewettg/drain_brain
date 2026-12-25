"""Push notifications for alert state changes: email (SMTP) and/or a webhook. A no-op until at least one
channel is configured; sending never raises. This is a cut-down version of the same design already used for
the home Pi fleet (`home_rasppi_setup/patchbay/alerts.py`): same two channels, same idea of a webhook URL
that is simply POSTed to (which is what ntfy.sh, Home Assistant webhooks and most push services accept), same
persisted daily Budget. It drops that file's "non-critical alerts only get 70% of the budget" split, because
every alert type here (float, power, battery, bottle, missed dose, offline) is something worth knowing about;
there is no low-priority "reminder" tier to protect the budget from.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from typing import Any, Dict, List, Optional, Tuple

from . import db

log = logging.getLogger("brain_drain_hub.notify")
SUBJECT_PREFIX = "[drain_brain] "
MAX_BODY = 3500            # ntfy.sh accepts messages up to 4096 bytes
BUDGET_KEY = "notify_budget"

# kind -> (ntfy priority, ntfy tag/emoji). kind is the alert type for an "open", or "<type>_recovered" for a
# "close" -- other push services simply ignore these headers.
LOOK: Dict[str, Tuple[str, str]] = {
    "float_alarm": ("max", "sweat_drops"), "float_alarm_recovered": ("default", "white_check_mark"),
    "power_lost": ("default", "battery"), "power_lost_recovered": ("default", "electric_plug"),
    "battery_low": ("default", "battery"), "battery_low_recovered": ("default", "white_check_mark"),
    "bottle_low": ("default", "droplet"), "bottle_low_recovered": ("default", "white_check_mark"),
    "bottle_empty": ("high", "no_entry"), "bottle_empty_recovered": ("default", "white_check_mark"),
    "missed_dose": ("high", "alarm_clock"), "missed_dose_recovered": ("default", "white_check_mark"),
    "offline": ("high", "satellite"), "offline_recovered": ("default", "white_check_mark"),
    "test": ("default", "bell"),
}

_MESSAGES = {
    "float_alarm": "the float switch is tripped (flood). Dispensing is paused.",
    "float_alarm_recovered": "the float switch is dry again.",
    "power_lost": "lost 24 VAC power and is running on battery.",
    "power_lost_recovered": "24 VAC power is back.",
    "battery_low": "battery is low.",
    "battery_low_recovered": "battery is back to a safe level.",
    "bottle_low": "the bottle is getting low.",
    "bottle_low_recovered": "the bottle was refilled.",
    "bottle_empty": "the bottle is empty. It will not dispense until refilled.",
    "bottle_empty_recovered": "the bottle was refilled.",
    "missed_dose_recovered": "the missed-dose alert was acknowledged.",
    "offline": "has not reported in. It may be off, out of Wi-Fi range, or dead.",
    "offline_recovered": "is back online.",
}


def message_body(device_name: str, atype: str, action: str, data: Dict[str, Any]) -> str:
    if atype == "missed_dose" and action == "open":
        return (f"{device_name} missed a scheduled dose (entry #{data.get('entry', '?')}, about "
                 f"{int(data.get('late_s', 0))}s late). It was NOT made up -- the device was likely off or busy "
                 f"at the time. Check why, then acknowledge it on the device's dashboard.")
    kind = atype if action == "open" else f"{atype}_recovered"
    return f"{device_name} {_MESSAGES.get(kind, f'{atype} {action}')}"


def channels(cfg: Dict[str, Any]) -> List[str]:
    out = []
    if str(cfg.get("alert_email") or "").strip() and str(cfg.get("smtp_host") or "").strip():
        out.append("email")
    if str(cfg.get("alert_webhook") or "").strip():
        out.append("webhook")
    return out


def _send_email(cfg: Dict[str, Any], subject: str, body: str, kind: str = "") -> None:
    to = [a.strip() for a in str(cfg["alert_email"]).replace(";", ",").split(",") if a.strip()]
    msg = EmailMessage()
    msg["Subject"] = SUBJECT_PREFIX + subject
    msg["From"] = str(cfg.get("smtp_from") or "").strip() or "drain-brain-hub@localhost"
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    host, port = str(cfg["smtp_host"]).strip(), int(cfg.get("smtp_port") or 25)
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context())
    else:
        smtp = smtplib.SMTP(host, port, timeout=15)
    with smtp:
        if port != 465 and cfg.get("smtp_tls", True):
            try:
                smtp.starttls(context=ssl.create_default_context())
            except smtplib.SMTPNotSupportedError:
                pass                                  # a plain relay on the home network: carry on without it
        if cfg.get("smtp_user"):
            smtp.ehlo_or_helo_if_needed()
            offered = (smtp.esmtp_features.get("auth") or "").upper().split()
            smtp.user, smtp.password = str(cfg["smtp_user"]), str(cfg.get("smtp_password") or "")
            if "PLAIN" in offered or "LOGIN" not in offered:
                smtp.auth("PLAIN", smtp.auth_plain, initial_response_ok=True)
            else:
                smtp.auth("LOGIN", smtp.auth_login)
        smtp.send_message(msg)


def _send_webhook(cfg: Dict[str, Any], subject: str, body: str, kind: str = "") -> None:
    headers = {"Content-Type": "text/plain; charset=utf-8",
               "Title": (SUBJECT_PREFIX + subject).encode("ascii", "replace").decode()}
    if kind in LOOK:
        headers["Priority"], headers["Tags"] = LOOK[kind]
    req = urllib.request.Request(str(cfg["alert_webhook"]).strip(), data=body[:MAX_BODY].encode("utf-8"),
                                 method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise RuntimeError("the push service says its message limit has been reached (HTTP 429)") from exc
        raise


def send(cfg: Dict[str, Any], subject: str, body: str, kind: str = "") -> Tuple[bool, List[str]]:
    """Send through every configured channel. Returns (anything delivered, names of the channels that worked)."""
    delivered: List[str] = []
    for name in channels(cfg):
        try:
            (_send_email if name == "email" else _send_webhook)(cfg, subject, body, kind)
            delivered.append(name)
        except Exception as exc:  # noqa: BLE001  (a notification problem must never become a second problem)
            log.warning("ALERT delivery via %s failed: %s", name, exc)
    return bool(delivered), delivered


DAY = 86400.0


class Budget:
    """Keeps the number of pushes small, so a free push service (ntfy.sh allows 250 messages a day) is never at
    risk, and stops a flapping condition (e.g. a float sensor bouncing) from alerting in a loop.
    `state` is a plain dict the caller persists -- here, a JSON blob in the hub's own database (see db.kv_*).
    """

    def __init__(self, state: Dict[str, Any], limit: int = 20, min_gap_sec: float = 600.0):
        self.s, self.limit, self.min_gap = state, max(1, int(limit)), float(min_gap_sec)

    def _prune(self, now: float) -> None:
        self.s["sent"] = [x for x in self.s.get("sent", []) if now - x[0] < DAY]

    def used(self, now: float) -> int:
        self._prune(now)
        return len(self.s["sent"])

    def check(self, kind: str, now: float) -> Optional[str]:
        """None if this alert may be sent now, else the reason it may not."""
        if kind == "test":
            return None
        if now < self.s.get("next_try", 0.0):
            return "a recent delivery failed; waiting before trying again"
        if self.used(now) >= self.limit:
            return f"the limit of {self.limit} alerts per 24 hours has been reached"
        if now - self.s.get(f"last_{kind}", 0.0) < self.min_gap:
            return f"the same alert fired again within {int(self.min_gap // 60)} minutes (ignored so it can't loop)"
        return None

    def record_sent(self, kind: str, now: float) -> None:
        self._prune(now)
        self.s["sent"].append([now, kind])
        self.s["fails"], self.s["next_try"] = 0, 0.0
        self.s[f"last_{kind}"] = now

    def record_failure(self, now: float) -> None:
        self.s["fails"] = self.s.get("fails", 0) + 1
        self.s["next_try"] = now + min(3600.0, 300.0 * 2 ** (self.s["fails"] - 1))


def dispatch(settings, conn, device_id: int, changes: List[Tuple[str, str, Dict[str, Any]]]) -> None:
    """Push a notification for each (action, alert_type, event_data) change, subject to the daily Budget.
    No-op if no channel is configured, or if `changes` is empty. Never raises."""
    cfg = settings.notify_cfg()
    if not changes or not channels(cfg):
        return
    row = conn.execute("SELECT name FROM devices WHERE id=?", (device_id,)).fetchone()
    name = row["name"] if row else f"device {device_id}"
    state = db.kv_get(conn, BUDGET_KEY, {})
    budget = Budget(state, limit=settings.alert_daily_limit, min_gap_sec=settings.alert_min_gap_minutes * 60)
    now = time.time()
    for action, atype, data in changes:
        kind = atype if action == "open" else f"{atype}_recovered"
        why_not = budget.check(kind, now)
        if why_not:
            log.info("notify: skipped %s for %s: %s", kind, name, why_not)
            continue
        body = message_body(name, atype, action, data)
        ok, delivered = send(cfg, f"{name}: {atype.replace('_', ' ')}" if action == "open" else f"{name}: recovered",
                             body, kind)
        budget.record_sent(kind, now) if ok else budget.record_failure(now)
        log.info("notify: %s for %s -> %s", kind, name, delivered if ok else "failed")
    db.kv_set(conn, BUDGET_KEY, budget.s)


def send_test(settings, conn) -> Tuple[bool, List[str]]:
    """POST /api/v1/notify/test: a manual check that channels are wired up. Always allowed; still recorded."""
    cfg = settings.notify_cfg()
    ok, delivered = send(cfg, "test", "This is a test notification from drain_brain_hub.", "test")
    state = db.kv_get(conn, BUDGET_KEY, {})
    Budget(state).record_sent("test", time.time())
    db.kv_set(conn, BUDGET_KEY, state)
    return ok, delivered
