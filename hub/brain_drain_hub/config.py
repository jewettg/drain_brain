import os
from dataclasses import dataclass


@dataclass
class Settings:
    db_path: str
    secret_key: str            # Fernet key (urlsafe base64, 32 bytes)
    admin_password: str
    poll_interval: float = 60  # seconds; 0 disables the background poller
    public_url: str = ""       # if set, added to each device's webhook list on add

    # Push notifications (brain_drain_hub/notify.py): a no-op until alert_webhook and/or alert_email+smtp_host
    # are set. alert_webhook is a plain POST URL, e.g. an ntfy.sh topic -- the same pattern used for the home
    # Pi fleet's alerts.
    alert_webhook: str = ""
    alert_email: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_tls: bool = True
    alert_daily_limit: int = 20
    alert_min_gap_minutes: int = 10
    # healthchecks.io (or similar) ping URL: pinged once per successful poll loop, so an outside service warns
    # you if the hub itself -- not just a device -- stops running. Same role as the home Pis' `home-pis` check.
    heartbeat_url: str = ""
    # LAN scan (brain_drain_hub/core.py scan_lan): the CIDR to probe for new devices, e.g.
    # "192.168.100.0/24". Empty means auto-detect the hub's own /24 at scan time.
    scan_cidr: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        for var in ("HUB_SECRET_KEY", "HUB_ADMIN_PASSWORD"):
            if not os.environ.get(var):
                raise SystemExit(f"{var} must be set (see README)")
        return cls(
            db_path=os.environ.get("HUB_DB", "hub.db"),
            secret_key=os.environ["HUB_SECRET_KEY"],
            admin_password=os.environ["HUB_ADMIN_PASSWORD"],
            poll_interval=float(os.environ.get("HUB_POLL_INTERVAL", "60")),
            public_url=os.environ.get("HUB_PUBLIC_URL", "").rstrip("/"),
            alert_webhook=os.environ.get("HUB_ALERT_WEBHOOK", ""),
            alert_email=os.environ.get("HUB_ALERT_EMAIL", ""),
            smtp_host=os.environ.get("HUB_SMTP_HOST", ""),
            smtp_port=int(os.environ.get("HUB_SMTP_PORT", "587")),
            smtp_user=os.environ.get("HUB_SMTP_USER", ""),
            smtp_password=os.environ.get("HUB_SMTP_PASSWORD", ""),
            smtp_from=os.environ.get("HUB_SMTP_FROM", ""),
            smtp_tls=os.environ.get("HUB_SMTP_TLS", "1") not in ("0", "false", "False"),
            alert_daily_limit=int(os.environ.get("HUB_ALERT_DAILY_LIMIT", "20")),
            alert_min_gap_minutes=int(os.environ.get("HUB_ALERT_MIN_GAP_MINUTES", "10")),
            heartbeat_url=os.environ.get("HUB_HEARTBEAT_URL", ""),
            scan_cidr=os.environ.get("HUB_SCAN_CIDR", ""),
        )

    def notify_cfg(self) -> dict:
        return {"alert_webhook": self.alert_webhook, "alert_email": self.alert_email, "smtp_host": self.smtp_host,
                "smtp_port": self.smtp_port, "smtp_user": self.smtp_user, "smtp_password": self.smtp_password,
                "smtp_from": self.smtp_from, "smtp_tls": self.smtp_tls}
