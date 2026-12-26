import asyncio
import base64
import html
import json
import sqlite3
import time

from fastapi.testclient import TestClient

from brain_drain_hub import core, notify
from brain_drain_hub.app import create_app
from brain_drain_hub.db import connect
from conftest import TOKEN, authed, free_port, wait_for
import sim_device


def signed(sim_dev, ev: dict):
    body = json.dumps(ev, separators=(",", ":")).encode()
    return body, {"X-DrainBrain-Signature": core.sign(TOKEN, body), "Content-Type": "application/json"}


def event(sim, seq, etype, data=None):
    return {"device_id": sim.sim.device_id, "seq": seq, "time": int(time.time()), "type": etype, "data": data or {}}


def alert_types(client, state="open"):
    return sorted(a["type"] for a in client.get("/api/v1/alerts", params={"state": state}).json())


# ---- security / storage ---------------------------------------------------

def test_auth_required_and_token_encrypted(client, settings, dev_id):
    anon = TestClient(client.app)
    assert anon.get("/").status_code == 401
    assert anon.get("/api/v1/devices").status_code == 401
    assert anon.get("/healthz").status_code == 200
    row = connect(settings.db_path).execute("SELECT token_enc FROM devices").fetchone()
    assert TOKEN not in row["token_enc"]
    assert "token_enc" not in client.get("/api/v1/devices").json()[0]


# ---- browser login (session cookie), vs the API's Basic Auth --------------

def test_browser_navigation_redirects_to_login_not_a_basic_popup(client):
    anon = TestClient(client.app, follow_redirects=False)
    r = anon.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/"
    assert "WWW-Authenticate" not in r.headers          # the whole point: no native Basic-Auth popup
    # the API keeps its own, unrelated challenge
    assert anon.get("/api/v1/devices").headers["WWW-Authenticate"] == 'Basic realm="brain_drain_hub"'


def test_login_page_and_session_cookie(client, settings):
    anon = TestClient(client.app)
    assert "Sign in" in anon.get("/login").text
    bad = anon.post("/login", data={"password": "wrong", "next": "/"})
    assert bad.status_code == 200 and "Wrong password" in bad.text
    ok = anon.post("/login", data={"password": "pw", "next": "/"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    assert "session" in ok.cookies
    # the cookie alone, no Basic header at all, is enough for every browser-facing page
    assert anon.get("/").status_code == 200
    assert "Fleet" in anon.get("/").text
    assert anon.get("/alerts").status_code == 200
    # logging out drops the session; the cookie is deleted and reusing it fails again
    out = anon.post("/logout", follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"] == "/login"
    assert anon.get("/").status_code == 401


# ---- administration: change the dashboard/API password --------------------

def test_admin_password_change_requires_current_password(client):
    assert "Administration" in client.get("/").text
    page = client.get("/admin")
    assert page.status_code == 200 and "Change dashboard password" in page.text
    bad = client.post("/ui/admin/password", data={"current": "wrong", "new": "newpass1", "confirm": "newpass1"})
    assert bad.status_code == 200 and "Current password is wrong" in bad.text
    # old password still works -- nothing changed
    assert client.get("/api/v1/devices").status_code == 200


def test_admin_password_change_rejects_mismatch_and_short(client):
    r = client.post("/ui/admin/password", data={"current": "pw", "new": "abc123xy", "confirm": "different"})
    assert "match" in r.text
    r = client.post("/ui/admin/password", data={"current": "pw", "new": "short", "confirm": "short"})
    assert "at least 8" in r.text


def test_admin_password_change_takes_effect_immediately(client, settings):
    # a session-cookie browser, logged in with the old password, changes it
    browser = TestClient(client.app)
    browser.post("/login", data={"password": "pw", "next": "/"})
    r = browser.post("/ui/admin/password", data={"current": "pw", "new": "newpass1", "confirm": "newpass1"})
    assert r.status_code == 200 and "Password changed" in r.text
    # that browser's own cookie session stays valid without re-entering anything
    assert browser.get("/").status_code == 200
    # a client still using Basic Auth with the old password is now rejected
    assert client.get("/api/v1/devices").status_code == 401
    # the API's Basic Auth works again once it uses the new password
    anon = TestClient(client.app)
    anon.headers["Authorization"] = "Basic " + base64.b64encode(b"admin:newpass1").decode()
    assert anon.get("/api/v1/devices").status_code == 200
    # and a fresh browser login needs the new password too
    fresh = TestClient(client.app)
    assert "Wrong password" in fresh.post("/login", data={"password": "pw", "next": "/"}).text
    assert fresh.post("/login", data={"password": "newpass1", "next": "/"}, follow_redirects=False).status_code == 303


# ---- LAN scan for new devices -----------------------------------------------

class _FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeClient:
    """Stands in for httpx.AsyncClient: scan_lan's own logic (filtering by device_id, sorting,
    already_added) is what's under test, not real network I/O."""
    REPLIES = {
        "127.0.0.1": _FakeResp(200, {"device_id": "drain-brain-aaaa", "name": "unit-a", "firmware": "1",
                                      "token_set": True, "provisioning": False}),
        "127.0.0.2": _FakeResp(200, {"device_id": "drain-brain-bbbb", "name": "unit-b", "firmware": "1",
                                      "token_set": False, "provisioning": True}),   # still in setup
    }

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        ip = url.split("//")[1].split("/")[0]
        if ip not in self.REPLIES:
            raise __import__("httpx").ConnectError("refused")   # most of a /30+ subnet: nothing listening
        return self.REPLIES[ip]


def test_scan_lan_finds_devices_by_info_footprint(monkeypatch):
    monkeypatch.setattr(core.httpx, "AsyncClient", _FakeClient)
    found = asyncio.run(core.scan_lan(settings=None, known_addresses={"127.0.0.1:80"}, cidr="127.0.0.0/30"))
    assert [d["address"] for d in found] == ["127.0.0.1", "127.0.0.2"]
    a, b = found
    assert a["already_added"] is True and a["device_id"] == "drain-brain-aaaa"
    assert b["already_added"] is False and b["provisioning"] is True and b["token_set"] is False


def test_ui_scan_route_renders_add_form_for_new_unprovisioned_shows_setup_link(client, monkeypatch):
    async def fake_scan(settings, known):
        return [
            {"address": "127.0.0.1", "device_id": "drain-brain-aaaa", "name": "unit-a", "firmware": "1",
             "provisioning": False, "token_set": True, "already_added": False},
            {"address": "127.0.0.2", "device_id": "drain-brain-bbbb", "name": "unit-b", "firmware": "1",
             "provisioning": True, "token_set": False, "already_added": False},
        ]
    monkeypatch.setattr(core, "scan_lan", fake_scan)
    r = client.get("/ui/scan")
    assert r.status_code == 200
    assert 'value="127.0.0.1"' in r.text and "needs Wi-Fi setup" in r.text
    assert "http://127.0.0.2/" in r.text


# ---- webhook: HMAC + dedupe ----------------------------------------------

def test_hook_hmac_and_dedupe(client, sim, dev_id, settings):
    body, hdr = signed(sim, event(sim, 1, "boot"))
    assert client.post(f"/hook/{dev_id}", content=body, headers=hdr).json() == {"ok": True, "duplicate": False}
    assert client.post(f"/hook/{dev_id}", content=body, headers=hdr).json() == {"ok": True, "duplicate": True}
    bad = dict(hdr, **{"X-DrainBrain-Signature": "00" * 32})
    assert client.post(f"/hook/{dev_id}", content=body, headers=bad).status_code == 401
    assert client.post(f"/hook/{dev_id}", content=body).status_code == 401
    tampered = body.replace(b"boot", b"fault")
    assert client.post(f"/hook/{dev_id}", content=tampered, headers=hdr).status_code == 401
    assert client.post("/hook/999", content=body, headers=hdr).status_code == 404
    n = connect(settings.db_path).execute("SELECT COUNT(*) FROM events WHERE seq=1").fetchone()[0]
    assert n == 1


def test_hook_rejects_wrong_device_uid(client, sim, dev_id):
    ev = event(sim, 1, "boot")
    ev["device_id"] = "someone-else"
    body, hdr = signed(sim, ev)
    assert client.post(f"/hook/{dev_id}", content=body, headers=hdr).status_code == 400


def test_alert_open_and_close_from_events(client, sim, dev_id):
    def push(seq, etype, data=None):
        body, hdr = signed(sim, event(sim, seq, etype, data))
        assert client.post(f"/hook/{dev_id}", content=body, headers=hdr).status_code == 200

    start = sim.sim.seq  # keep seq numbers ahead of anything the poll backfilled
    push(start + 1, "float_alarm")
    push(start + 2, "power_lost")
    push(start + 3, "bottle_low")
    assert {"float_alarm", "power_lost", "bottle_low"} <= set(alert_types(client))
    push(start + 4, "float_cleared")
    push(start + 5, "power_restored")
    push(start + 6, "bottle_inserted")
    assert alert_types(client) == []
    assert {"float_alarm", "power_lost", "bottle_low"} <= set(alert_types(client, "closed"))


def test_alert_not_duplicated_and_ack(client, sim, dev_id):
    for seq in (sim.sim.seq + 1, sim.sim.seq + 2):
        body, hdr = signed(sim, event(sim, seq, "float_alarm"))
        client.post(f"/hook/{dev_id}", content=body, headers=hdr)
    alerts = client.get("/api/v1/alerts").json()
    assert [a["type"] for a in alerts] == ["float_alarm"]
    assert client.post(f"/api/v1/alerts/{alerts[0]['id']}/ack").json() == {"acknowledged": True}
    assert client.get("/api/v1/alerts").json()[0]["ack_by"] == "admin"


# ---- polling + backfill ----------------------------------------------------

def test_poll_status_updates_and_backfills(client, sim, dev_id, settings):
    sim.sim.fault("float_alarm")
    sim.sim.fault("power_lost")
    assert asyncio.run(core.poll_device(settings, dev_id))
    d = client.get("/api/v1/devices").json()[0]
    assert d["online"] == 1 and d["status"]["float"] == "alarm" and d["state"] == "alarm"
    assert d["last_seq"] == sim.sim.seq
    assert {"float_alarm", "power_lost"} <= set(alert_types(client))
    types = [e["type"] for e in client.get(f"/api/v1/devices/{dev_id}/events").json()]
    assert "float_alarm" in types and "power_lost" in types
    # recovery observed by poll alone closes status-derived alerts
    sim.sim.fault("power_restored")
    asyncio.run(core.poll_device(settings, dev_id))
    assert "power_lost" not in alert_types(client)


def test_status_alerts_for_bottle_and_battery(client, sim, dev_id, settings):
    client.post(f"/api/v1/devices/{dev_id}/dispense", json={"ml": 450})  # 10% left
    assert "bottle_low" in alert_types(client)
    client.post(f"/api/v1/devices/{dev_id}/dispense", json={"ml": 100})  # clamps to 50 -> empty
    assert "bottle_empty" in alert_types(client) and "bottle_low" not in alert_types(client)
    client.post(f"/api/v1/devices/{dev_id}/bottle/reset", json={})
    assert alert_types(client) == []


def test_dashboard_pages_render(client, sim, dev_id):
    assert "Fleet" in client.get("/").text
    sim.sim.fault("float_alarm")
    asyncio.run(core.poll_device(client.app.state.settings, dev_id))
    assert "card alarm" in client.get("/fragments/fleet").text
    page = client.get(f"/devices/{dev_id}").text
    assert "Dispense now" in page and "Schedule" in page
    assert "float_alarm" in client.get("/alerts").text


# ---- commands + audit ------------------------------------------------------

def test_dispense_proxy_and_audit(client, sim, dev_id):
    r = client.post(f"/api/v1/devices/{dev_id}/dispense", json={"ml": 25})
    assert r.status_code == 200 and r.json()["actual_ml"] == 25
    assert sim.sim.bottle["remaining_ml"] == 475
    assert client.get("/api/v1/devices").json()[0]["status"]["bottle"]["remaining_ml"] == 475  # refreshed
    audit = client.get(f"/api/v1/devices/{dev_id}/audit").json()
    assert audit[0]["action"] == "dispense" and audit[0]["actor"] == "admin" and audit[0]["result"] == "ok"
    assert json.loads(audit[0]["params_json"]) == {"ml": 25}


def test_command_errors_pass_through_and_are_audited(client, sim, dev_id):
    sim.sim.fault("bottle_removed")
    r = client.post(f"/api/v1/devices/{dev_id}/dispense", json={"ml": 5})
    assert r.status_code == 409 and "bottle_missing" in r.json()["error"]["message"]
    assert client.get(f"/api/v1/devices/{dev_id}/audit").json()[0]["result"] == "error 409 bottle_missing"
    assert client.post(f"/api/v1/devices/{dev_id}/bottle/reset", json={"capacity_ml": 400}).status_code == 200
    assert sim.sim.bottle == {"capacity_ml": 400.0, "remaining_ml": 400.0, "present": True}
    sim.stop()
    assert client.post(f"/api/v1/devices/{dev_id}/dispense", json={"ml": 5}).status_code == 502
    assert "unreachable" in client.get(f"/api/v1/devices/{dev_id}/audit").json()[0]["result"]


def test_schedule_get_put_and_ui_form(client, sim, dev_id):
    doc = {"entries": [{"days": ["mon", "thu"], "time": "09:00", "ml": 10}]}
    assert client.put(f"/api/v1/devices/{dev_id}/schedule", json=doc).status_code == 200
    assert client.get(f"/api/v1/devices/{dev_id}/schedule").json() == doc
    assert '"time": "09:00"' in html.unescape(client.get(f"/devices/{dev_id}").text)
    r = client.post(f"/ui/devices/{dev_id}/schedule", data={"schedule": "{not json"})
    assert "Invalid JSON" in r.text
    r = client.post(f"/ui/devices/{dev_id}/dispense", data={"ml": "5"})
    assert "Dispensed 5 mL" in r.text
    actions = [a["action"] for a in client.get(f"/api/v1/devices/{dev_id}/audit").json()]
    assert "schedule_put" in actions and "dispense" in actions
    assert "schedule_get" not in actions  # reads are not audited


# ---- offline detection -----------------------------------------------------

def test_offline_detection_and_recovery(client, sim, dev_id, settings):
    assert core.check_offline(settings) == []                       # fresh: still online
    assert core.check_offline(settings, int(time.time()) + 3 * 60 - 5) == []  # < 3 intervals
    assert core.check_offline(settings, int(time.time()) + 3 * 60 + 5) == [dev_id]
    assert "offline" in alert_types(client)
    assert client.get("/api/v1/devices").json()[0]["state"] == "offline"
    assert core.check_offline(settings, int(time.time()) + 600) == []  # no duplicate alert
    assert alert_types(client).count("offline") == 1
    assert asyncio.run(core.poll_device(settings, dev_id))             # device answers again
    assert "offline" not in alert_types(client)


def test_poll_failure_when_device_down(client, sim, dev_id, settings):
    sim.stop()
    assert asyncio.run(core.poll_device(settings, dev_id)) is False


# ---- missed dose ------------------------------------------------------------

def test_missed_dose_alert_from_event_and_other_skip_reasons_ignored(client, sim, dev_id):
    def push(seq, etype, data=None):
        body, hdr = signed(sim, event(sim, seq, etype, data))
        assert client.post(f"/hook/{dev_id}", content=body, headers=hdr).status_code == 200

    start = sim.sim.seq
    push(start + 1, "dispense_skipped", {"reason": "busy"})       # not a missed dose: must not alert
    assert "missed_dose" not in alert_types(client)
    push(start + 2, "dispense_skipped", {"reason": "missed", "entry": 3, "late_s": 500})
    assert "missed_dose" in alert_types(client)
    push(start + 3, "missed_dose_cleared")
    assert "missed_dose" not in alert_types(client)
    assert "missed_dose" in alert_types(client, "closed")


def test_missed_dose_safety_net_from_status_poll(client, sim, dev_id, settings):
    # Simulate the push never arriving: flip the device's own latch without emitting an event.
    sim.sim.missed_dose, sim.sim.missed_detail = True, {"reason": "missed", "entry": 1, "late_s": 999}
    assert asyncio.run(core.poll_device(settings, dev_id))
    assert "missed_dose" in alert_types(client)
    sim.sim.missed_dose = False
    assert asyncio.run(core.poll_device(settings, dev_id))
    assert "missed_dose" not in alert_types(client)


# ---- notifications ----------------------------------------------------------

def test_notify_not_called_when_unconfigured(client, sim, dev_id, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "send", lambda *a, **k: calls.append(a) or (True, ["webhook"]))
    body, hdr = signed(sim, event(sim, sim.sim.seq + 1, "float_alarm"))
    client.post(f"/hook/{dev_id}", content=body, headers=hdr)
    assert calls == []   # no alert_webhook/alert_email configured in the `settings` fixture


def test_notify_sends_on_open_and_close_and_respects_budget(client, sim, dev_id, settings, monkeypatch):
    settings.alert_webhook = "http://example.invalid/ntfy"
    settings.alert_min_gap_minutes = 10
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, subject, body, kind="": sent.append(kind) or (True, ["webhook"]))

    def push(seq, etype, data=None):
        body_, hdr = signed(sim, event(sim, seq, etype, data))
        assert client.post(f"/hook/{dev_id}", content=body_, headers=hdr).status_code == 200

    start = sim.sim.seq
    push(start + 1, "float_alarm")
    push(start + 2, "dispense_skipped", {"reason": "missed", "entry": 7, "late_s": 42})
    assert sent == ["float_alarm", "missed_dose"]
    push(start + 3, "float_cleared")
    assert sent == ["float_alarm", "missed_dose", "float_alarm_recovered"]
    # a second float_alarm within the min-gap window is suppressed (anti-flap)
    push(start + 4, "float_alarm")
    assert sent == ["float_alarm", "missed_dose", "float_alarm_recovered"]
    # budget state actually persisted, so it survives a hub restart
    row = connect(settings.db_path).execute("SELECT value FROM kv WHERE key='notify_budget'").fetchone()
    assert json.loads(row["value"])["sent"]


def test_notify_offline_open_and_recovered(client, sim, dev_id, settings, monkeypatch):
    settings.alert_webhook = "http://example.invalid/ntfy"
    sent = []
    monkeypatch.setattr(notify, "send", lambda cfg, subject, body, kind="": sent.append(kind) or (True, ["webhook"]))
    assert core.check_offline(settings, int(time.time()) + 3 * 60 + 5) == [dev_id]
    assert sent == ["offline"]
    assert asyncio.run(core.poll_device(settings, dev_id))
    assert sent == ["offline", "offline_recovered"]


def test_notify_config_and_test_endpoints(client, settings, monkeypatch):
    assert client.get("/api/v1/notify/config").json() == {
        "channels": [], "daily_limit": settings.alert_daily_limit,
        "min_gap_minutes": settings.alert_min_gap_minutes, "heartbeat_configured": False}
    assert client.post("/api/v1/notify/test").status_code == 409
    settings.alert_webhook = "http://example.invalid/ntfy"
    monkeypatch.setattr(notify, "send", lambda *a, **k: (True, ["webhook"]))
    assert client.get("/api/v1/notify/config").json()["channels"] == ["webhook"]
    r = client.post("/api/v1/notify/test")
    assert r.status_code == 200 and r.json()["delivered"] == ["webhook"]
    assert "Sent via webhook" in client.post("/ui/notify/test").text
    assert "Notifications" in client.get("/alerts").text


# ---- end to end: simulator pushes webhooks to a live hub --------------------

def test_end_to_end_webhook_push_and_catch_up(make_sim, settings):
    hub_port = free_port()
    import uvicorn, threading
    hub = uvicorn.Server(uvicorn.Config(create_app(settings), port=hub_port, log_level="warning"))
    t = threading.Thread(target=hub.run, daemon=True)
    sim = make_sim("e2e", hook_urls=[f"http://127.0.0.1:{hub_port}/hook/1"])
    c = authed(create_app(settings))  # same DB, used for queries only
    # hub is down: events queue on the device
    sim.sim.fault("float_alarm")
    time.sleep(1.5)
    t.start()
    assert wait_for(lambda: hub.started)
    try:
        assert c.post("/api/v1/devices", json={"address": sim.address, "token": TOKEN}).json()["id"] == 1
        # queued float_alarm is delivered once the hub is reachable (retry/backoff on the device)
        assert wait_for(lambda: "float_alarm" in alert_types(c))
        sim.sim.fault("power_lost")
        assert wait_for(lambda: "power_lost" in alert_types(c))
        sim.sim.fault("power_restored")
        assert wait_for(lambda: "power_lost" not in alert_types(c))
        assert sim.sim.cursors[f"http://127.0.0.1:{hub_port}/hook/1"] == sim.sim.seq
    finally:
        hub.should_exit = True
        t.join(5)
