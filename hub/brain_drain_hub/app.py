import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import alerts, core, db, notify
from .config import Settings
from .core import DeviceError, SIG_HEADER
from .labels import label

HERE = Path(__file__).parent


def fmt_ts(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def fmt_num(value, decimals=1):
    """None-safe, trailing-zero-free number formatting for the UI (e.g. 95.17427825927734 -> "95.2")."""
    if value is None:
        return "-"
    try:
        v = round(float(value), decimals)
    except (TypeError, ValueError):
        return str(value)
    return str(int(v)) if decimals == 0 else f"{v:g}"


def card_state(d: dict) -> str:
    """CSS class for a fleet card: grey offline, red float alarm, amber warnings, green ok."""
    if not d["online"]:
        return "offline"
    st = d["status"]
    if st.get("float") == "alarm":
        return "alarm"
    b = st.get("bottle") or {}
    if (st.get("power") == "battery" or (st.get("battery_pct") or 100) <= alerts.BATTERY_LOW_PCT
            or (b.get("pct") is not None and b["pct"] <= alerts.BOTTLE_LOW_PCT) or not b.get("present", True)):
        return "warn"
    return "ok"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    db.init(settings.db_path)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(core.poll_loop(settings)) if settings.poll_interval > 0 else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Drain Brain Hub", lifespan=lifespan)
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    tpl = Jinja2Templates(directory=HERE / "templates")
    tpl.env.filters["ts"] = fmt_ts
    tpl.env.filters["num"] = fmt_num
    tpl.env.filters["label"] = label
    # auto_error=False: never let FastAPI's own HTTPBasic dependency force a native browser popup by
    # itself. Every 401 below is raised explicitly, so headers (and whether to even send
    # WWW-Authenticate) are always our own choice.
    basic = HTTPBasic(realm="brain_drain_hub", auto_error=False)
    app.state.sessions = {}            # cookie value -> created (epoch); in-memory, a restart logs everyone out
    SESSION_MAX_AGE = 30 * 86400

    ADMIN_PW_KEY = "admin_password_override"

    def current_admin_password() -> str:
        """The live admin password: a dashboard-set override (kv table) if one exists, else the
        HUB_ADMIN_PASSWORD env value. Checking the kv table means a password change here takes
        effect immediately, with no service restart and no edit to the env file."""
        c = conn()
        try:
            return db.kv_get(c, ADMIN_PW_KEY) or settings.admin_password
        finally:
            c.close()

    def check_creds(creds: HTTPBasicCredentials | None) -> bool:
        return bool(creds) and secrets.compare_digest(creds.username, "admin") and secrets.compare_digest(creds.password, current_admin_password())

    def current_session_user(request: Request) -> str | None:
        token = request.cookies.get("session")
        created = app.state.sessions.get(token) if token else None
        if created and time.time() - created < SESSION_MAX_AGE:
            return "admin"
        return None

    # Placeholder auth: one shared admin password from env (roles/SSO come later). Used by the JSON API
    # only; scripts and the existing test suite use this, unchanged, with the usual 401 + WWW-Authenticate.
    def auth(creds: HTTPBasicCredentials = Depends(basic)) -> str:
        if not check_creds(creds):
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": 'Basic realm="brain_drain_hub"'})
        return "admin"

    # Used by every browser-facing page and form. A session cookie (set by /login) or Basic Auth both
    # work, but on failure this NEVER sends WWW-Authenticate: a browser hitting a page with neither gets a
    # plain 401 (caught by http_exc below and turned into a redirect to /login for a real page load), never
    # the native browser Basic-Auth popup -- which is what was looping forever in Safari.
    def web_auth(request: Request, creds: HTTPBasicCredentials | None = Depends(basic)) -> str:
        return current_session_user(request) or ("admin" if check_creds(creds) else _unauthenticated())

    def _unauthenticated():
        raise HTTPException(401, "Please sign in")

    def conn():
        return db.connect(settings.db_path)

    def get_dev(c, dev_id: int):
        d = c.execute("SELECT * FROM devices WHERE id=?", (dev_id,)).fetchone()
        if d is None:
            raise HTTPException(404, "no such device")
        return d

    def dev_view(r) -> dict:
        d = dict(r)
        d.pop("token_enc")
        d["status"] = json.loads(d.pop("status_json") or "{}")
        d["state"] = card_state(d)
        return d

    def fleet():
        c = conn()
        try:
            return [dev_view(r) for r in c.execute("SELECT * FROM devices ORDER BY name")]
        finally:
            c.close()

    def render(request, name, **ctx):
        return tpl.TemplateResponse(request, name, ctx)

    async def run(dev_id, actor, action, method, path, body=None):
        c = conn()
        try:
            dev = get_dev(c, dev_id)
        finally:
            c.close()
        try:
            return await core.command(settings, dev, actor, action, method, path, body)
        except DeviceError as e:
            raise HTTPException(502 if e.status == 0 else e.status, f"{e.code}: {e.message}")

    # ---- unauthenticated: webhook receiver and health ----------------------
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.post("/hook/{device_id}")
    async def hook(device_id: int, request: Request):
        body = await request.body()
        c = conn()
        try:
            dev = c.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
            if dev is None:
                raise HTTPException(404, "unknown device")
            if not core.verify(core.dev_token(settings, dev), body, request.headers.get(SIG_HEADER)):
                raise HTTPException(401, "bad signature")
            try:
                ev = json.loads(body)
                int(ev["seq"]); str(ev["type"])
            except (ValueError, KeyError, TypeError):
                raise HTTPException(400, "malformed event")
            if dev["uid"] and ev.get("device_id") not in (None, dev["uid"]):
                raise HTTPException(400, "device_id mismatch")
            prev_seq = dev["last_seq"]
            new = core.ingest_event(settings, c, device_id, ev)
            core.touch_seen(settings, c, device_id)
            c.commit()
        finally:
            c.close()
        if new and int(ev["seq"]) > prev_seq + 1:  # gap: pull what we missed
            try:
                c = conn()
                d2 = get_dev(c, device_id)
                c.close()
                d2 = dict(d2); d2["last_seq"] = prev_seq
                await core.backfill(settings, d2)
            except DeviceError:
                pass
        return {"ok": True, "duplicate": not new}

    # ---- login (session cookie for the browser; see web_auth above) --------
    @app.get("/login", response_class=HTMLResponse)
    def ui_login_form(request: Request, next: str = "/"):
        if current_session_user(request):
            return RedirectResponse(next or "/", status_code=303)
        return render(request, "login.html", error=None, next=next)

    @app.post("/login", response_class=HTMLResponse)
    def ui_login(request: Request, password: str = Form(...), next: str = Form("/")):
        if not secrets.compare_digest(password, current_admin_password()):
            return render(request, "login.html", error="Wrong password.", next=next)
        token = secrets.token_urlsafe(32)
        app.state.sessions[token] = time.time()
        resp = RedirectResponse(next or "/", status_code=303)
        resp.set_cookie("session", token, httponly=True, samesite="lax", max_age=SESSION_MAX_AGE)
        return resp

    @app.post("/logout")
    def ui_logout(request: Request):
        app.state.sessions.pop(request.cookies.get("session"), None)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie("session")
        return resp

    # ---- administration -----------------------------------------------------
    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_admin(request: Request):
        return render(request, "admin.html", nav_alerts=open_alert_count(), error=None, ok=None)

    @app.post("/ui/admin/password", response_class=HTMLResponse)
    def ui_admin_password(request: Request, actor: str = Depends(web_auth),
                           current: str = Form(...), new: str = Form(...), confirm: str = Form(...)):
        def again(error):
            return render(request, "admin.html", nav_alerts=open_alert_count(), error=error, ok=None)
        if not secrets.compare_digest(current, current_admin_password()):
            return again("Current password is wrong.")
        if new != confirm:
            return again("New password and confirmation don't match.")
        if len(new) < 8:
            return again("New password must be at least 8 characters.")
        c = conn()
        try:
            db.kv_set(c, ADMIN_PW_KEY, new)
            c.commit()
        finally:
            c.close()
        # This browser's own session stays valid; every other signed-in session (and any script
        # still using the old Basic Auth password) will need the new one on its next request.
        return render(request, "admin.html", nav_alerts=open_alert_count(), error=None,
                       ok="Password changed. Update any saved scripts or bookmarks that use Basic Auth.")

    # ---- JSON API -----------------------------------------------------------
    api = [Depends(auth)]

    @app.get("/api/v1/devices", dependencies=api)
    def api_devices():
        return fleet()

    @app.post("/api/v1/devices", dependencies=api)
    async def api_add(payload: dict, actor: str = Depends(auth)):
        try:
            dev_id = await core.add_device(settings, payload.get("name"), payload["address"], payload["token"], actor)
        except KeyError:
            raise HTTPException(400, "address and token required")
        except DeviceError as e:
            raise HTTPException(502, f"{e.code}: {e.message}")
        await core.poll_device(settings, dev_id)
        return {"id": dev_id}

    @app.get("/api/v1/devices/{dev_id}/events", dependencies=api)
    def api_events(dev_id: int, limit: int = 100):
        c = conn()
        try:
            rows = c.execute("SELECT seq,ts,type,data_json FROM events WHERE device_id=? ORDER BY seq DESC LIMIT ?",
                             (dev_id, limit)).fetchall()
        finally:
            c.close()
        return [{"seq": r["seq"], "ts": r["ts"], "type": r["type"], "data": json.loads(r["data_json"])} for r in rows]

    @app.post("/api/v1/devices/{dev_id}/dispense")
    async def api_dispense(dev_id: int, payload: dict, actor: str = Depends(auth)):
        return await run(dev_id, actor, "dispense", "POST", "/dispense", payload)

    @app.post("/api/v1/devices/{dev_id}/bottle/reset")
    async def api_bottle_reset(dev_id: int, payload: dict | None = None, actor: str = Depends(auth)):
        return await run(dev_id, actor, "bottle_reset", "POST", "/bottle/reset", payload or {})

    @app.get("/api/v1/devices/{dev_id}/schedule", dependencies=api)
    async def api_schedule_get(dev_id: int):
        return await run(dev_id, "admin", "schedule_get", "GET", "/schedule")

    @app.put("/api/v1/devices/{dev_id}/schedule")
    async def api_schedule_put(dev_id: int, payload: dict, actor: str = Depends(auth)):
        return await run(dev_id, actor, "schedule_put", "PUT", "/schedule", payload)

    @app.get("/api/v1/devices/{dev_id}/audit", dependencies=api)
    def api_audit(dev_id: int):
        c = conn()
        try:
            return [dict(r) for r in c.execute("SELECT * FROM audit_log WHERE device_id=? ORDER BY id DESC", (dev_id,))]
        finally:
            c.close()

    @app.get("/api/v1/alerts", dependencies=api)
    def api_alerts(state: str = "open"):
        c = conn()
        try:
            return [dict(r) for r in c.execute("SELECT * FROM alerts WHERE state=? ORDER BY id DESC", (state,))]
        finally:
            c.close()

    @app.get("/api/v1/notify/config", dependencies=api)
    def api_notify_config():
        """What's configured, with no secrets: lets the dashboard show "notifications are/aren't set up"."""
        return {"channels": notify.channels(settings.notify_cfg()), "daily_limit": settings.alert_daily_limit,
                "min_gap_minutes": settings.alert_min_gap_minutes, "heartbeat_configured": bool(settings.heartbeat_url)}

    @app.post("/api/v1/notify/test", dependencies=api)
    def api_notify_test():
        c = conn()
        try:
            ok, delivered = notify.send_test(settings, c)
            c.commit()
        finally:
            c.close()
        if not ok:
            raise HTTPException(409, "no channel configured, or delivery failed (check the hub's logs)")
        return {"delivered": delivered}

    @app.post("/api/v1/devices/{dev_id}/float/clear")
    async def api_float_clear(dev_id: int, actor: str = Depends(auth)):
        return await run(dev_id, actor, "float_clear", "POST", "/float/clear")

    @app.post("/api/v1/devices/{dev_id}/missed_dose/clear")
    async def api_missed_dose_clear(dev_id: int, actor: str = Depends(auth)):
        return await run(dev_id, actor, "missed_dose_clear", "POST", "/missed_dose/clear")

    @app.get("/api/v1/devices/{dev_id}/diagnostics", dependencies=api)
    async def api_diag_get(dev_id: int):
        return await run(dev_id, "admin", "diag_get", "GET", "/diagnostics")

    @app.post("/api/v1/devices/{dev_id}/diagnostics", dependencies=api)
    async def api_diag_set(dev_id: int, payload: dict, actor: str = Depends(auth)):
        return await run(dev_id, actor, "diag_set", "POST", "/diagnostics", payload)

    @app.get("/api/v1/devices/{dev_id}/backup", dependencies=api)
    async def api_backup_get(dev_id: int):
        return await run(dev_id, "admin", "backup_get", "GET", "/backup")

    @app.put("/api/v1/devices/{dev_id}/backup")
    async def api_backup_put(dev_id: int, payload: dict, actor: str = Depends(auth)):
        return await run(dev_id, actor, "backup_restore", "PUT", "/backup", payload)

    @app.post("/api/v1/alerts/{alert_id}/ack")
    def api_ack(alert_id: int, actor: str = Depends(auth)):
        c = conn()
        try:
            ok = alerts.acknowledge(c, alert_id, actor)
            c.execute("INSERT INTO audit_log(ts,actor,action,params_json,result) VALUES(?,?,?,?,?)",
                      (db.now(), actor, "alert_ack", json.dumps({"alert_id": alert_id}), "ok" if ok else "noop"))
            c.commit()
        finally:
            c.close()
        return {"acknowledged": ok}

    # ---- UI (server-rendered + htmx) ----------------------------------------
    def open_alert_count():
        c = conn()
        try:
            return c.execute("SELECT COUNT(*) FROM alerts WHERE state='open' AND ack_by IS NULL").fetchone()[0]
        finally:
            c.close()

    @app.get("/fragments/nav_alerts", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_nav_alerts(request: Request):
        """Polled from the header on every page, so the Alerts badge (and anything else driven by open-alert
        state) updates on its own -- no full page reload needed to notice a new or acknowledged alert."""
        n = open_alert_count()
        return HTMLResponse(f'<span class="badge">{n}</span>' if n else "")

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_dashboard(request: Request):
        return render(request, "dashboard.html", devices=fleet(), nav_alerts=open_alert_count(), error=None)

    @app.get("/fragments/fleet", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_fleet(request: Request):
        return render(request, "_cards.html", devices=fleet())

    @app.get("/ui/scan", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    async def ui_scan(request: Request):
        c = conn()
        try:
            known = {r["address"] for r in c.execute("SELECT address FROM devices")}
        finally:
            c.close()
        try:
            found = await core.scan_lan(settings, known)
            error = None
        except (ValueError, OSError) as e:
            found, error = [], f"Scan failed: {e}"
        return render(request, "_scan_results.html", found=found, error=error)

    @app.post("/ui/devices")
    async def ui_add(request: Request, name: str = Form(""), address: str = Form(...), token: str = Form(...),
                     actor: str = Depends(web_auth)):
        try:
            dev_id = await core.add_device(settings, name or None, address, token, actor)
        except DeviceError as e:
            return render(request, "dashboard.html", devices=fleet(), nav_alerts=open_alert_count(),
                          error=f"Could not add device: {e.code}: {e.message}")
        await core.poll_device(settings, dev_id)
        return RedirectResponse(f"/devices/{dev_id}", status_code=303)

    @app.post("/ui/devices/{dev_id}/delete")
    def ui_delete(dev_id: int, actor: str = Depends(web_auth)):
        c = conn()
        try:
            for t in ("devices WHERE id", "events WHERE device_id", "alerts WHERE device_id",
                      "status_samples WHERE device_id"):
                c.execute(f"DELETE FROM {t}=?", (dev_id,))
            c.execute("INSERT INTO audit_log(ts,actor,device_id,action,result) VALUES(?,?,?,?,?)",
                      (db.now(), actor, dev_id, "device_delete", "ok"))
            c.commit()
        finally:
            c.close()
        return RedirectResponse("/", status_code=303)

    def device_ctx(dev_id: int, **extra):
        c = conn()
        try:
            dev = dev_view(get_dev(c, dev_id))
            events = [dict(r) for r in c.execute(
                "SELECT seq,ts,type,data_json FROM events WHERE device_id=? ORDER BY seq DESC LIMIT 30", (dev_id,))]
            open_alerts = [dict(r) for r in c.execute(
                "SELECT * FROM alerts WHERE device_id=? AND state='open'", (dev_id,))]
        finally:
            c.close()
        return dict(dev=dev, events=events, open_alerts=open_alerts, nav_alerts=open_alert_count(), **extra)

    @app.get("/devices/{dev_id}", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    async def ui_device(request: Request, dev_id: int):
        try:
            schedule = json.dumps(await run(dev_id, "admin", "schedule_get", "GET", "/schedule"), indent=2)
        except HTTPException:
            schedule = ""
        return render(request, "device.html", **device_ctx(dev_id, schedule=schedule, msg=None))

    @app.get("/fragments/device/{dev_id}", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_device_fragment(request: Request, dev_id: int):
        return render(request, "_device_live.html", **device_ctx(dev_id))

    async def action_msg(request, coro, ok_text):
        try:
            await coro
            return render(request, "_msg.html", ok=True, text=ok_text)
        except HTTPException as e:
            return render(request, "_msg.html", ok=False, text=str(e.detail))

    @app.post("/ui/devices/{dev_id}/dispense", response_class=HTMLResponse)
    async def ui_dispense(request: Request, dev_id: int, ml: float = Form(...), actor: str = Depends(web_auth)):
        return await action_msg(request, run(dev_id, actor, "dispense", "POST", "/dispense", {"ml": ml}),
                                f"Dispensed {ml:g} mL")

    @app.post("/ui/devices/{dev_id}/bottle_reset", response_class=HTMLResponse)
    async def ui_bottle_reset(request: Request, dev_id: int, actor: str = Depends(web_auth)):
        return await action_msg(request, run(dev_id, actor, "bottle_reset", "POST", "/bottle/reset", {}),
                                "Bottle marked full")

    @app.post("/ui/devices/{dev_id}/schedule", response_class=HTMLResponse)
    async def ui_schedule(request: Request, dev_id: int, schedule: str = Form(...), actor: str = Depends(web_auth)):
        try:
            doc = json.loads(schedule)
        except ValueError as e:
            return render(request, "_msg.html", ok=False, text=f"Invalid JSON: {e}")
        return await action_msg(request, run(dev_id, actor, "schedule_put", "PUT", "/schedule", doc),
                                "Schedule saved")

    @app.post("/ui/devices/{dev_id}/float_clear", response_class=HTMLResponse)
    async def ui_float_clear(request: Request, dev_id: int, actor: str = Depends(web_auth)):
        return await action_msg(request, run(dev_id, actor, "float_clear", "POST", "/float/clear"),
                                "Float alarm cleared")

    @app.post("/ui/devices/{dev_id}/missed_dose_clear", response_class=HTMLResponse)
    async def ui_missed_dose_clear(request: Request, dev_id: int, actor: str = Depends(web_auth)):
        return await action_msg(request, run(dev_id, actor, "missed_dose_clear", "POST", "/missed_dose/clear"),
                                "Missed-dose alert cleared")

    # ---- diagnostics (device page) -------------------------------------------
    async def diag_fragment(request, dev_id):
        try:
            diag = await run(dev_id, "admin", "diag_get", "GET", "/diagnostics")
            error = None
        except HTTPException as e:
            diag, error = {"enabled": False, "inputs": {}}, str(e.detail)
        return render(request, "_diagnostics.html", dev_id=dev_id, diag=diag, error=error)

    @app.get("/fragments/device/{dev_id}/diag", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    async def ui_diag_fragment(request: Request, dev_id: int):
        return await diag_fragment(request, dev_id)

    @app.post("/ui/devices/{dev_id}/diag/toggle", response_class=HTMLResponse)
    async def ui_diag_toggle(request: Request, dev_id: int, enabled: str = Form(...), actor: str = Depends(web_auth)):
        try:
            await run(dev_id, actor, "diag_set", "POST", "/diagnostics", {"enabled": enabled == "on"})
        except HTTPException:
            pass
        return await diag_fragment(request, dev_id)

    @app.post("/ui/devices/{dev_id}/diag/led", response_class=HTMLResponse)
    async def ui_diag_led(request: Request, dev_id: int, index: int = Form(...), on: str = Form(...),
                          actor: str = Depends(web_auth)):
        try:
            await run(dev_id, actor, "diag_led", "POST", "/diagnostics/led", {"index": index, "on": on == "on"})
        except HTTPException:
            pass
        return await diag_fragment(request, dev_id)

    @app.post("/ui/devices/{dev_id}/diag/pulse", response_class=HTMLResponse)
    async def ui_diag_pulse(request: Request, dev_id: int, output: str = Form(...), ms: int = Form(...),
                            actor: str = Depends(web_auth)):
        try:
            await run(dev_id, actor, "diag_pulse", "POST", "/diagnostics/pulse", {"output": output, "ms": ms})
        except HTTPException:
            pass
        return await diag_fragment(request, dev_id)

    # ---- backup (device page) -------------------------------------------------
    @app.get("/devices/{dev_id}/backup.json", dependencies=[Depends(web_auth)])
    async def ui_backup_download(dev_id: int):
        data = await run(dev_id, "admin", "backup_get", "GET", "/backup")
        c = conn()
        try:
            fname = (get_dev(c, dev_id)["name"] or "device").replace(" ", "_") + "-backup.json"
        finally:
            c.close()
        return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    @app.post("/ui/devices/{dev_id}/backup/restore", response_class=HTMLResponse)
    async def ui_backup_restore(request: Request, dev_id: int, file: UploadFile = File(...),
                                actor: str = Depends(web_auth)):
        raw = await file.read()
        try:
            doc = json.loads(raw)
        except ValueError:
            return render(request, "_msg.html", ok=False, text="That file isn't valid JSON.")
        return await action_msg(request, run(dev_id, actor, "backup_restore", "PUT", "/backup", doc),
                                "Backup restored")

    # ---- events (its own tab, every device, newest first) ---------------------
    def events_ctx(device_id: int | None):
        c = conn()
        try:
            q = "SELECT e.*, d.name AS device_name FROM events e JOIN devices d ON d.id=e.device_id "
            params = []
            if device_id:
                q += "WHERE e.device_id=? "
                params.append(device_id)
            q += "ORDER BY e.ts DESC, e.seq DESC LIMIT 200"
            return {"events": [dict(r) for r in c.execute(q, params)]}
        finally:
            c.close()

    @app.get("/events", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_events(request: Request, device: int | None = None):
        return render(request, "events.html", nav_alerts=open_alert_count(), devices=fleet(),
                      device_filter=device, **events_ctx(device))

    @app.get("/fragments/events", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_events_fragment(request: Request, device: int | None = None):
        return render(request, "_events_list.html", device_filter=device, **events_ctx(device))

    @app.get("/alerts", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_alerts(request: Request):
        return render(request, "alerts.html", nav_alerts=open_alert_count(),
                      notify_channels=notify.channels(settings.notify_cfg()), notify_limit=settings.alert_daily_limit,
                      notify_gap=settings.alert_min_gap_minutes, notify_heartbeat=bool(settings.heartbeat_url),
                      **alert_lists())

    @app.post("/ui/notify/test", response_class=HTMLResponse)
    def ui_notify_test(request: Request, actor: str = Depends(web_auth)):
        c = conn()
        try:
            ok, delivered = notify.send_test(settings, c)
            c.commit()
        finally:
            c.close()
        return render(request, "_msg.html", ok=ok,
                      text=f"Sent via {', '.join(delivered)}" if ok else "No channel configured, or delivery failed")

    @app.get("/alerts/fragment", response_class=HTMLResponse, dependencies=[Depends(web_auth)])
    def ui_alerts_fragment(request: Request):
        return render(request, "_alert_lists.html", **alert_lists())

    def alert_lists():
        c = conn()
        try:
            q = ("SELECT a.*, d.name AS device_name FROM alerts a JOIN devices d ON d.id=a.device_id "
                 "WHERE a.state=? ORDER BY a.id DESC LIMIT 50")
            return dict(open_=[dict(r) for r in c.execute(q, ("open",))],
                        closed=[dict(r) for r in c.execute(q, ("closed",))])
        finally:
            c.close()

    @app.post("/ui/alerts/{alert_id}/ack", response_class=HTMLResponse)
    def ui_ack(request: Request, alert_id: int, actor: str = Depends(web_auth)):
        api_ack(alert_id, actor)
        return render(request, "_alert_lists.html", **alert_lists())

    @app.exception_handler(HTTPException)
    async def http_exc(request: Request, exc: HTTPException):
        # A real browser page load (not htmx, not the JSON API, not a script) sends an Accept header that
        # prefers text/html. For exactly those, an unauthenticated 401 with no WWW-Authenticate (i.e. a
        # web_auth failure, never the API's auth failure, which always carries that header) means "no
        # session cookie": send them to the login page instead of showing raw JSON.
        if (exc.status_code == 401 and not (exc.headers or {}).get("WWW-Authenticate")
                and "text/html" in request.headers.get("accept", "")):
            return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
        return JSONResponse({"error": {"message": exc.detail}}, status_code=exc.status_code, headers=exc.headers)

    return app


def main() -> None:
    import os
    import uvicorn
    uvicorn.run(create_app(), host=os.environ.get("HUB_HOST", "127.0.0.1"), port=int(os.environ.get("HUB_PORT", "8000")))
