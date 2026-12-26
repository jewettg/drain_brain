"""Hub logic: device I/O, event ingest, polling, offline detection, audited commands."""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
import sqlite3

import httpx

from . import alerts, crypto, notify
from .config import Settings
from .db import connect, now

SIG_HEADER = "X-DrainBrain-Signature"
BACKFILL_LIMIT = 200


class DeviceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message = status, code, message


def base_url(address: str) -> str:
    a = address.strip().rstrip("/")
    return (a if "://" in a else "http://" + a) + "/api/v1"


async def call(address: str, token: str | None, method: str, path: str, body=None, timeout: float = 5.0):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.request(method, base_url(address) + path, json=body, headers=headers)
    except httpx.HTTPError as e:
        raise DeviceError(0, "unreachable", str(e) or type(e).__name__) from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        raise DeviceError(r.status_code, err.get("code", "device_error"), err.get("message", r.text[:200]))
    return data


def sign(token: str, body: bytes) -> str:
    return hmac.new(token.encode(), body, hashlib.sha256).hexdigest()


def verify(token: str, body: bytes, signature: str | None) -> bool:
    return bool(signature) and hmac.compare_digest(sign(token, body), signature.strip().lower())


def dev_token(settings: Settings, dev: sqlite3.Row) -> str:
    return crypto.decrypt(settings.secret_key, dev["token_enc"])


# ---- adding devices -------------------------------------------------------

def local_subnet() -> str:
    """The hub host's own /24, guessed from the interface it'd use to reach the internet (no
    packet actually sent -- UDP connect() just picks a route). Used only when scan_cidr is unset."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    finally:
        s.close()
    return str(ipaddress.ip_network(f"{ip}/24", strict=False))


async def scan_lan(settings: Settings, known_addresses: set[str], cidr: str | None = None,
                    timeout: float = 0.6, concurrency: int = 64) -> list[dict]:
    """Probes every host in a /24 (or the given CIDR) for drain_brain's unauthenticated GET /info --
    the same footprint a browser gets from the device's own dashboard with no token. A plain-text
    JSON body naming the model and a device_id of the form 'drain-brain-xxxxxx' is distinctive enough
    that nothing else on a home LAN is likely to answer the same way on port 80."""
    net = ipaddress.ip_network(cidr or settings.scan_cidr or local_subnet(), strict=False)
    known_ips = {a.split(":")[0] for a in known_addresses}
    sem = asyncio.Semaphore(concurrency)
    found: list[dict] = []

    async def probe(ip: str, client: httpx.AsyncClient):
        async with sem:
            try:
                r = await client.get(f"http://{ip}/api/v1/info")
            except httpx.HTTPError:
                return
        if r.status_code != 200:
            return
        try:
            info = r.json()
        except ValueError:
            return
        if not str(info.get("device_id", "")).startswith("drain-brain"):
            return   # not one of ours
        found.append({
            "address": ip, "device_id": info.get("device_id"), "name": info.get("name") or "",
            "firmware": info.get("firmware") or "", "provisioning": bool(info.get("provisioning")),
            "token_set": bool(info.get("token_set")), "already_added": ip in known_ips,
        })

    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
        await asyncio.gather(*(probe(str(h), client) for h in net.hosts()))
    found.sort(key=lambda d: tuple(int(p) for p in d["address"].split(".")))
    return found


async def add_device(settings: Settings, name: str | None, address: str, token: str, actor: str = "admin") -> int:
    info = await call(address, None, "GET", "/info")
    token_enc = crypto.encrypt(settings.secret_key, token)
    conn = connect(settings.db_path)
    try:
        cur = conn.execute(
            "INSERT INTO devices(uid,name,address,token_enc,fw_version,created) VALUES(?,?,?,?,?,?)",
            (info.get("id"), name or info.get("name") or address, address, token_enc, info.get("firmware"), now()))
        dev_id = cur.lastrowid
        conn.execute("INSERT INTO audit_log(ts,actor,device_id,action,params_json,result) VALUES(?,?,?,?,?,?)",
                     (now(), actor, dev_id, "device_add", json.dumps({"address": address}), "ok"))
        conn.commit()
    finally:
        conn.close()
    if settings.public_url:  # best effort: register our hook URL on the device
        try:
            url = f"{settings.public_url}/hook/{dev_id}"
            cfg = await call(address, token, "GET", "/config")
            hooks = list(cfg.get("webhooks", []))
            if url not in hooks:
                await call(address, token, "PUT", "/config", {"webhooks": hooks + [url]})
        except DeviceError:
            pass
    return dev_id


# ---- event ingest ---------------------------------------------------------

def ingest_event(settings: Settings, conn: sqlite3.Connection, dev_id: int, ev: dict) -> bool:
    """Store an event, deduplicating on (device_id, seq). Returns True if new."""
    seq = int(ev["seq"])
    ts = int(ev.get("time") or now())
    cur = conn.execute("INSERT OR IGNORE INTO events(device_id,seq,ts,type,data_json) VALUES(?,?,?,?,?)",
                       (dev_id, seq, ts, str(ev["type"]), json.dumps(ev.get("data") or {})))
    if cur.rowcount == 0:
        return False
    changes = alerts.apply_event(conn, dev_id, ev["type"], ev.get("data") or {}, ts)
    notify.dispatch(settings, conn, dev_id, changes)
    conn.execute("UPDATE devices SET last_seq=MAX(last_seq,?) WHERE id=?", (seq, dev_id))
    return True


def touch_seen(settings: Settings, conn: sqlite3.Connection, dev_id: int) -> None:
    conn.execute("UPDATE devices SET last_seen=?, online=1 WHERE id=?", (now(), dev_id))
    if alerts.close_alert(conn, dev_id, "offline"):
        notify.dispatch(settings, conn, dev_id, [("close", "offline", {})])


async def backfill(settings: Settings, dev: sqlite3.Row) -> int:
    token, since, n = dev_token(settings, dev), dev["last_seq"], 0
    while True:
        data = await call(dev["address"], token, "GET", f"/events?since={since}&limit={BACKFILL_LIMIT}")
        evs = data.get("events", [])
        conn = connect(settings.db_path)
        try:
            for ev in sorted(evs, key=lambda e: e["seq"]):
                n += ingest_event(settings, conn, dev["id"], ev)
                since = max(since, ev["seq"])
            conn.commit()
        finally:
            conn.close()
        if len(evs) < BACKFILL_LIMIT:
            return n


# ---- polling --------------------------------------------------------------

async def poll_device(settings: Settings, dev_id: int) -> bool:
    conn = connect(settings.db_path)
    try:
        dev = conn.execute("SELECT * FROM devices WHERE id=?", (dev_id,)).fetchone()
    finally:
        conn.close()
    if dev is None:
        return False
    try:
        st = await call(dev["address"], dev_token(settings, dev), "GET", "/status")
    except DeviceError:
        return False
    was_offline = not dev["online"]
    if was_offline or st.get("event_seq", 0) > dev["last_seq"]:
        try:
            await backfill(settings, dev)
        except DeviceError:
            pass
    conn = connect(settings.db_path)
    try:
        b = st.get("bottle") or {}
        conn.execute("UPDATE devices SET status_json=? WHERE id=?", (json.dumps(st), dev_id))
        conn.execute("INSERT INTO status_samples VALUES(?,?,?,?,?,?,?)",
                     (dev_id, now(), st.get("power"), st.get("battery_pct"), b.get("pct"), st.get("float"), st.get("mode")))
        touch_seen(settings, conn, dev_id)
        changes = alerts.reconcile_status(conn, dev_id, st)
        notify.dispatch(settings, conn, dev_id, changes)
        conn.commit()
    finally:
        conn.close()
    return True


def check_offline(settings: Settings, at: int | None = None) -> list[int]:
    """Mark devices silent for 3 poll intervals offline and open an alert. Returns newly offline device ids."""
    at = at or now()
    limit = 3 * settings.poll_interval
    conn = connect(settings.db_path)
    out = []
    try:
        for d in conn.execute("SELECT id,last_seen,created FROM devices").fetchall():
            if at - (d["last_seen"] or d["created"]) > limit:
                conn.execute("UPDATE devices SET online=0 WHERE id=?", (d["id"],))
                if alerts.open_alert(conn, d["id"], "offline", at):
                    notify.dispatch(settings, conn, d["id"], [("open", "offline", {})])
                    out.append(d["id"])
        conn.commit()
    finally:
        conn.close()
    return out


async def poll_all(settings: Settings) -> None:
    conn = connect(settings.db_path)
    ids = [r["id"] for r in conn.execute("SELECT id FROM devices")]
    conn.close()
    await asyncio.gather(*(poll_device(settings, i) for i in ids))
    check_offline(settings)


async def ping_heartbeat(settings: Settings) -> None:
    """Best-effort ping to an outside dead-man's-switch (e.g. healthchecks.io), once per successful poll loop.
    If the hub itself -- or the Pi it runs on, or the internet -- stops, the pings stop, and that service
    warns you on its own after its grace period. Same role as the home Pi fleet's `home-pis` check."""
    if not settings.heartbeat_url:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            await c.get(settings.heartbeat_url)
    except httpx.HTTPError:
        pass


async def poll_loop(settings: Settings) -> None:
    while True:
        try:
            await poll_all(settings)
            await ping_heartbeat(settings)
        except Exception:  # keep the poller alive
            pass
        await asyncio.sleep(settings.poll_interval)


# ---- commands (proxied to the device and audited) -------------------------

async def command(settings: Settings, dev: sqlite3.Row, actor: str, action: str, method: str, path: str, body=None):
    result, err = "ok", None
    try:
        data = await call(dev["address"], dev_token(settings, dev), method, path, body)
    except DeviceError as e:
        result, err, data = f"error {e.status} {e.code}", e, None
    if method != "GET":  # reads are not audited; every write is
        conn = connect(settings.db_path)
        try:
            conn.execute("INSERT INTO audit_log(ts,actor,device_id,action,params_json,result) VALUES(?,?,?,?,?,?)",
                         (now(), actor, dev["id"], action, json.dumps(body), result))
            conn.commit()
        finally:
            conn.close()
    if err:
        raise err
    if method != "GET":
        await poll_device(settings, dev["id"])
    return data
