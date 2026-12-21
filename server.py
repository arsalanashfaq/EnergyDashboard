#!/usr/bin/env python3
"""Energy Dashboard — runs on your Mac, talks directly to your SunPower PVS6.

Python 3 standard library only. Your PVS6 serial stays on this Mac in
config.json (chmod 600); it is used only to log in to your own PVS6 on your
home network (user ssm_owner, password = last 5 chars of the serial).
"""
import base64
import calendar as cal
import csv
import io
import json
import os
import queue
import re
import smtplib
import socket
import ssl
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from email.message import EmailMessage
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
HISTORY_PATH = os.path.join(BASE, "history.jsonl")
ALERTS_PATH = os.path.join(BASE, "alerts.jsonl")
SENSE_STATE_PATH = os.path.join(BASE, "sense_state.json")
SENSE_AUDIT_PATH = os.path.join(BASE, "sense_audit.json")
FC_HISTORY_PATH = os.path.join(BASE, "forecast_history.json")
LOG_PATH = os.path.join(BASE, "collector.log")
STATIC = os.path.join(BASE, "static")
PORT = int(os.environ.get("PVS_DASH_PORT", "8765"))
STARTED = time.time()

DEFAULTS = {
    "host": "", "serial": "", "poll_seconds": 60,
    "expected_panels": 0, "retention_days": 365,
    "webhook_url": "", "ha_webhook_url": "",
    "alerts": {
        "gateway_offline_minutes": 5,
        "low_production_enabled": True, "low_production_kw": 0.5,
        "low_production_start": "10:00", "low_production_end": "14:00",
        "missing_inverters_enabled": True,
        "low_daily_enabled": True, "low_daily_kwh": 5.0, "low_daily_after": "18:00",
        "underperform_ratio": 0.88,
    },
    "email": {"smtp_host": "", "smtp_port": 587, "username": "", "password": "",
              "from": "", "to": "", "use_tls": True},
    "sense": {"enabled": False, "email": "", "password": "",
              "alerts_enabled": True, "long_run_hours": 2, "source": "sense"},
    "billing": {"rate_usd": 0.15, "fixed_charges_usd": 0, "cycle_start_day": 1},
    "system": {"capacity_kw": 0, "panel_w": 0},
    "forecast": {"zip": "", "tilt": 35, "azimuth": 180},
    "ui": {"tab_order": ["overview", "live", "history", "devices",
                         "sense", "forecast", "alerts", "settings"]},
}
config = json.loads(json.dumps(DEFAULTS))

# Gentle PVS6 polling (v2.9.4): the gateway's embedded web server
# may wedge under frequent local-API use, so cap how often we touch it no
# matter what the Settings interval or an open tab asks for. Sense's live
# stream is unaffected; only PVS6 solar/panel data gets this cadence.
PVS_MIN_POLL_SECONDS = 900          # livedata at most every 15 minutes
PVS_DEVICE_LIST_SECONDS = 3600      # full device list at most hourly
PVS_FAILURE_BACKOFF = (900, 1800, 3600)  # then hourly while it stays down

lock = threading.Lock()
poll_lock = threading.Lock()
state = {"connected": False, "last_poll": None, "last_success": None,
         "last_error": "", "live": None, "poll_count": 0, "poll_failures": 0,
         "consecutive_failures": 0, "next_poll_after": 0,
         "last_fallback_history": 0,
         "last_latency_ms": None, "active_alerts": {}, "notified": {}}
logs = []

# ---------------- streaming (Server-Sent Events) ----------------
_stream_clients = set()
_stream_lock = threading.Lock()


def stream_subscribe():
    q = queue.Queue(maxsize=8)
    with _stream_lock:
        _stream_clients.add(q)
    return q


def stream_unsubscribe(q):
    with _stream_lock:
        _stream_clients.discard(q)


def stream_client_count():
    with _stream_lock:
        return len(_stream_clients)


def system_specs():
    """The user's own array specs, from Settings — nothing about the array
    is hardcoded. capacity_kw falls back to panel_w x expected_panels."""
    s = config.get("system") or {}
    try:
        cap = float(s.get("capacity_kw") or 0)
    except Exception:
        cap = 0.0
    try:
        pw = float(s.get("panel_w") or 0)
    except Exception:
        pw = 0.0
    panels = int(config.get("expected_panels") or 0)
    if cap <= 0 and pw > 0 and panels > 0:
        cap = pw * panels / 1000.0
    return {"capacity_kw": round(cap, 3) if cap > 0 else 0,
            "panel_w": pw, "expected_panels": panels}


def build_status():
    h = health()
    h["live"] = state["live"]
    h["alerts"] = list(state["active_alerts"].values())
    h["streaming"] = True
    h["stream_clients"] = stream_client_count()
    h["system"] = system_specs()
    h["sense"] = sense_public()
    h["forecast_set"] = bool(str((config.get("forecast") or {}).get("zip") or "").strip())
    h["tab_order"] = (config.get("ui") or {}).get("tab_order") or []
    return h


def broadcast_status():
    if not stream_client_count():
        return
    payload = "data: " + json.dumps(build_status()) + "\n\n"
    with _stream_lock:
        clients = list(_stream_clients)
    for q in clients:
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass


def deep_merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v
    return dst


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            deep_merge(config, json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log_event("error", f"config load: {e}")
    state_configured()


def save_config_file():
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    state_configured()


def state_configured():
    pass  # configured is derived from config["serial"] where needed


def configured():
    return bool(config.get("serial"))


def log_event(kind, msg):
    entry = {"ts": time.time(), "kind": kind, "msg": str(msg)[:500]}
    logs.append(entry)
    del logs[:-300]
    try:
        with open(LOG_PATH, "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} [{kind}] {entry['msg']}\n")
    except OSError:
        pass


# ---------------- PVS6 client ----------------

class PVS:
    def __init__(self, host, serial):
        self.host, self.serial = host, serial
        self.ctx = ssl._create_unverified_context()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.ctx),
            urllib.request.HTTPCookieProcessor(CookieJar()))
        self.logged_in = False
        self.devices_doc = None
        self.devices_at = 0

    def _get(self, path, timeout=25):
        req = urllib.request.Request(f"https://{self.host}{path}")
        with self.opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")

    def login(self):
        token = base64.b64encode(f"ssm_owner:{self.serial[-5:]}".encode()).decode()
        req = urllib.request.Request(f"https://{self.host}/auth?login",
                                     headers={"Authorization": f"Basic {token}"})
        with self.opener.open(req, timeout=25) as resp:
            body = resp.read().decode("utf-8", "replace")
        if "session" not in body:
            raise RuntimeError(f"PVS6 login did not return a session: {body[:120]}")
        self.logged_in = True

    def _get_authed(self, path):
        if not self.logged_in:
            self.login()
        try:
            return self._get(path)
        except urllib.error.HTTPError as e:
            if e.code not in (401, 403):
                raise
            # Session expired: one re-login and one retry, never a loop.
            self.logged_in = False
            self.login()
            return self._get(path)

    def fetch_all(self, force_devices=False):
        live_raw = self._get_authed("/vars?match=livedata&fmt=obj")
        need_devices = (force_devices or self.devices_doc is None
                        or time.time() - self.devices_at >= PVS_DEVICE_LIST_SECONDS)
        devices_stale = False
        if need_devices:
            try:
                self.devices_doc = json.loads(
                    self._get_authed("/cgi-bin/dl_cgi/devices/list"))
                self.devices_at = time.time()
            except Exception:
                if self.devices_doc is None:
                    raise
                # Livedata worked; keep the cached panel list, mark it
                # stale, and retry the device list on the next poll
                # instead of failing the whole poll over it.
                devices_stale = True
                self.devices_at = time.time() - (
                    PVS_DEVICE_LIST_SECONDS - PVS_MIN_POLL_SECONDS)
        live = parse_all(json.loads(live_raw), self.devices_doc or {})
        live["devices_fetched_at"] = self.devices_at or None
        live["devices_stale"] = devices_stale
        return live


def fnum(v, default=None):
    try:
        x = float(v)
        return default if x != x else x
    except (TypeError, ValueError):
        return default


def parse_all(livedata, devices_doc):
    pv_p = fnum(livedata.get("/sys/livedata/pv_p"), 0.0)
    net_p = fnum(livedata.get("/sys/livedata/net_p"), 0.0)
    panels, supervisor, meters = [], {}, {}
    for d in devices_doc.get("devices", []):
        dtype = d.get("DEVICE_TYPE", "")
        if dtype == "Inverter":
            panels.append({"serial": d.get("SERIAL", ""), "panel": d.get("PANEL", ""),
                           "model": d.get("MODEL", ""), "state": d.get("STATE", ""),
                           "power_w": round((fnum(d.get("p_3phsum_kw"), 0.0) or 0.0) * 1000, 1),
                           "lifetime_kwh": fnum(d.get("ltea_3phsum_kwh")),
                           "temp_c": fnum(d.get("t_htsnk_degc")),
                           "last_seen": d.get("DATATIME", "")})
        elif dtype == "PVS":
            supervisor = {"serial": d.get("SERIAL", ""), "model": d.get("MODEL", ""),
                          "state": d.get("STATE", ""), "swver": d.get("SWVER", ""),
                          "hwver": d.get("HWVER", "")}
        elif dtype == "Power Meter":
            key = "production" if d.get("SERIAL", "").endswith("p") else "consumption"
            meters[key] = {"state": d.get("STATE", ""), "power_kw": fnum(d.get("p_3phsum_kw")),
                           "lifetime_kwh": fnum(d.get("net_ltea_3phsum_kwh"))}
    panels.sort(key=lambda p: p["serial"])
    return {"pv_kw": pv_p, "grid_kw": net_p,
            "grid_dir": "exporting" if net_p > 0.005 else ("importing" if net_p < -0.005 else "balanced"),
            "home_kw": pv_p - net_p,
            "pv_lifetime_kwh": fnum(livedata.get("/sys/livedata/pv_en")),
            "net_lifetime_kwh": fnum(livedata.get("/sys/livedata/net_en")),
            "home_lifetime_kwh": fnum(livedata.get("/sys/livedata/site_load_en")),
            "pvs_time": fnum(livedata.get("/sys/livedata/time")),
            "supervisor": supervisor, "meters": meters, "panels": panels}


# ---------------- history + summaries ----------------

def append_history(live):
    now = time.time()
    rec = {"ts": now, "pv_kw": live["pv_kw"], "home_kw": live["home_kw"],
           "grid_kw": live["grid_kw"], "pv_lifetime_kwh": live.get("pv_lifetime_kwh"),
           "home_lifetime_kwh": live.get("home_lifetime_kwh"),
           "net_lifetime_kwh": live.get("net_lifetime_kwh"),
           "pv_source": live.get("pv_source") or "pvs",
           "home_source": live.get("home_source") or "pvs"}
    if not live.get("devices_stale"):
        rec["panels"] = [{"s": p["serial"], "p": p["power_w"], "l": p["lifetime_kwh"],
                          "st": p["state"], "ls": p["last_seen"]} for p in live["panels"]]
    with open(HISTORY_PATH, "a") as f:
        f.write(json.dumps(rec) + "\n")


def read_history():
    out = []
    try:
        with open(HISTORY_PATH) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        pass
    out.sort(key=lambda r: r.get("ts", 0))
    return out


def period_bounds(period, now=None):
    now = now or datetime.now()
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return start_of_day, now
    if period == "week":
        return start_of_day - timedelta(days=start_of_day.weekday()), now
    if period == "month":
        return start_of_day.replace(day=1), now
    if period == "year":
        return start_of_day.replace(month=1, day=1), now
    return start_of_day, now


def summarize(records, start_dt, end_dt):
    lo, hi = start_dt.timestamp(), end_dt.timestamp()
    rs = [r for r in records if lo <= r.get("ts", 0) <= hi]
    if not rs:
        return {"generated_kwh": 0, "consumed_kwh": 0, "net_grid_kwh": 0,
                "import_kwh": 0, "export_kwh": 0, "peak_kw": 0, "peak_ts": None,
                "records": 0}
    def delta(key):
        vals = [r[key] for r in rs if r.get(key) is not None]
        return round(max(vals) - min(vals), 3) if len(vals) >= 2 else 0
    imp = exp = 0.0
    for a, b in zip(rs, rs[1:]):
        dt_h = max(0.0, (b["ts"] - a["ts"]) / 3600.0)
        if dt_h > 0.5:
            # Outage/sleep gap: one instantaneous grid reading must not be
            # integrated across hours with no records (it invents import or
            # export energy). Lifetime-counter deltas above still cover the
            # period total; only the in/out split skips the gap.
            continue
        g = a.get("grid_kw") or 0.0
        if g > 0:
            exp += g * dt_h
        else:
            imp += -g * dt_h
    peak = max(rs, key=lambda r: r.get("pv_kw") or 0)
    return {"generated_kwh": delta("pv_lifetime_kwh"), "consumed_kwh": delta("home_lifetime_kwh"),
            "net_grid_kwh": delta("net_lifetime_kwh"), "import_kwh": round(imp, 3),
            "export_kwh": round(exp, 3), "peak_kw": peak.get("pv_kw") or 0,
            "peak_ts": peak.get("ts"), "records": len(rs)}


def daily_totals(records, start_dt, end_dt):
    days = {}
    cur = start_dt.date()
    while cur <= end_dt.date():
        days[cur.isoformat()] = []
        cur += timedelta(days=1)
    for r in records:
        d = datetime.fromtimestamp(r["ts"]).date().isoformat()
        if d in days:
            days[d].append(r)
    out = []
    for d, rs in days.items():
        if rs:
            s = summarize(rs, datetime.fromisoformat(d), datetime.fromisoformat(d) + timedelta(days=1))
            out.append({"date": d, "generated_kwh": s["generated_kwh"],
                        "consumed_kwh": s["consumed_kwh"], "peak_kw": s["peak_kw"]})
    return out


def prune_history():
    days = int(config.get("retention_days") or 0)
    if days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    recs = read_history()
    keep = [r for r in recs if r.get("ts", 0) >= cutoff]
    removed = len(recs) - len(keep)
    if removed:
        with open(HISTORY_PATH, "w") as f:
            for r in keep:
                f.write(json.dumps(r) + "\n")
        log_event("info", f"retention pruned {removed} old history records")
    return removed


# ---------------- alerts + notifications ----------------

def hhmm(s):
    try:
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 0


def panel_last_seen_epoch(s):
    try:
        parts = [int(x) for x in s.split(",")]
        return cal.timegm(parts[:6] + [0, 0, 0])
    except Exception:
        return None


def evaluate_alerts(live):
    a = config["alerts"]
    now = datetime.now()
    found = {}
    last_ok = state["last_success"]
    if not last_ok or time.time() - last_ok > a["gateway_offline_minutes"] * 60:
        found["gateway_offline"] = ("critical", f"Gateway offline — no successful PVS6 poll for over {a['gateway_offline_minutes']} min. Last error: {state['last_error'] or 'none yet'}")
    if live:
        mins = now.hour * 60 + now.minute
        if a["low_production_enabled"] and hhmm(a["low_production_start"]) <= mins <= hhmm(a["low_production_end"]) and live["pv_kw"] < a["low_production_kw"]:
            found["low_production"] = ("warning", f"Low production: {live['pv_kw']:.2f} kW between {a['low_production_start']}–{a['low_production_end']} (threshold {a['low_production_kw']} kW)")
        expected = int(config.get("expected_panels") or 0)
        if a["missing_inverters_enabled"] and len(live["panels"]) < expected:
            found["missing_inverters"] = ("critical", f"Missing inverters: {len(live['panels'])} of {expected} panels reporting")
        if live["pv_kw"] > 0.3 and live.get("pvs_time"):
            stale = [p for p in live["panels"]
                     if panel_last_seen_epoch(p["last_seen"]) and live["pvs_time"] - panel_last_seen_epoch(p["last_seen"]) > 2700]
            if stale:
                found["stale_devices"] = ("warning", f"{len(stale)} inverter(s) have stale data (>45 min old) while the system is producing")
        if a["low_daily_enabled"] and mins >= hhmm(a["low_daily_after"]):
            recs = read_history()
            s, e = period_bounds("day", now)
            gen = summarize(recs, s, e)["generated_kwh"]
            if 0 < gen < a["low_daily_kwh"]:
                found["low_daily"] = ("warning", f"Low daily production: {gen} kWh by {a['low_daily_after']} (threshold {a['low_daily_kwh']} kWh)")
    scfg = config.get("sense") or {}
    if scfg.get("alerts_enabled", True) and _sense.get("ok") and _sense.get("ts") and time.time() - _sense["ts"] < 240:
        runs = state.setdefault("sense_runs", {})
        nowt = time.time()
        thr = float(scfg.get("long_run_hours") or 2)
        # "Other" and "Always On" are Sense categories, not appliances: they
        # are present whenever anything unidentified/standby is drawing, so
        # run-too-long and finished alerts on them are meaningless noise.
        for nm in list(runs):
            if nm.strip().lower() in ("other", "always on"):
                del runs[nm]
        seen_on = set()
        for d in _sense.get("devices_detail") or []:
            nm = (d.get("name") or "").strip()
            if not nm or nm.lower() in ("other", "always on"):
                continue
            if d.get("on") and (d.get("watts") or 0) > 5:
                seen_on.add(nm)
                runs.setdefault(nm, nowt)
                dur_h = (nowt - runs[nm]) / 3600.0
                if dur_h >= thr:
                    found[f"sense_long:{nm}"] = ("warning", f"{nm} has been running for {dur_h:.1f} h straight (Sense) — long-run threshold is {thr:g} h")
        for nm in list(runs):
            if nm not in seen_on:
                dur = nowt - runs.pop(nm)
                if dur >= 300:
                    found[f"sense_done:{nm}:{int(nowt)}"] = ("info", f"{nm} finished — ran for {dur / 60:.0f} min (Sense)")
    with lock:
        prev = state["active_alerts"]
        for key, (sev, msg) in found.items():
            if key not in prev:
                alert = {"rule": key, "severity": sev, "message": msg, "since": time.time()}
                prev[key] = alert
                try:
                    with open(ALERTS_PATH, "a") as f:
                        f.write(json.dumps(alert) + "\n")
                except OSError:
                    pass
                log_event("alert", msg)
                maybe_notify(alert)
        for key in list(prev):
            if key not in found:
                log_event("info", f"alert cleared: {key}")
                del prev[key]
        return list(prev.values())


def maybe_notify(alert):
    last = state["notified"].get(alert["rule"], 0)
    if time.time() - last < 3600:
        return
    state["notified"][alert["rule"]] = time.time()
    payload = {"event": "pvs6_alert", "alert": alert,
               "text": f"PVS6 alert ({alert['severity']}): {alert['message']}"}
    for url_key in ("webhook_url", "ha_webhook_url"):
        url = config.get(url_key, "")
        if url:
            try:
                req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10)
                log_event("info", f"webhook sent ({url_key}) for {alert['rule']}")
            except Exception as e:
                log_event("error", f"webhook {url_key} failed: {e}")
    em = config["email"]
    if em.get("smtp_host") and em.get("to"):
        try:
            send_email(f"PVS6 alert: {alert['rule']}", payload["text"])
        except Exception as e:
            log_event("error", f"email alert failed: {e}")


def send_email(subject, body):
    em = config["email"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = em.get("from") or em.get("username")
    msg["To"] = em["to"]
    msg.set_content(body)
    ctx = ssl.create_default_context()
    with smtplib.SMTP(em["smtp_host"], int(em.get("smtp_port") or 587), timeout=20) as s:
        if em.get("use_tls", True):
            s.starttls(context=ctx)
        if em.get("username"):
            s.login(em["username"], em.get("password", ""))
        s.send_message(msg)


def recent_alerts(limit=50):
    out = []
    try:
        with open(ALERTS_PATH) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except FileNotFoundError:
        pass
    return out[-limit:][::-1]


# ---------------- Sense integration (optional; unofficial cloud API) ----------------
# Sense has no official or local API. This uses the community `sense_energy`
# library (the same one Home Assistant uses) against Sense's cloud.
# When enabled and healthy, Sense becomes the source for home usage: its CTs
# clamp the mains, while the PVS6 keeps solar production and panel data.

_sense_client = None
_sense_trends_ts = 0
_stream_client = None
_stream_state = {"state": "off", "ts": None, "error": ""}
_sense = {"ok": False, "configured": False, "error": "", "ts": None,
          "home_w": None, "solar_w": None, "devices": [],
          "devices_detail": [], "voltage": [], "hz": None,
          "daily_usage_kwh": None, "daily_production_kwh": None,
          "periods": {}, "devices_periods": {}}
_sense_hours = {}
_pq_events = []
_pq_last_ts = 0
_sense_obs_ts = None
_sense_state_loaded = False


def _load_sense_state():
    global _sense_state_loaded, _pq_last_ts
    if _sense_state_loaded:
        return
    _sense_state_loaded = True
    try:
        with open(SENSE_STATE_PATH) as f:
            d = json.load(f)
        _sense_hours.update(d.get("hours") or {})
        _pq_events.extend(d.get("pq") or [])
        if _pq_events:
            _pq_last_ts = _pq_events[-1].get("ts", 0)
    except Exception:
        pass


def _save_sense_state():
    try:
        cutoff = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%dT%H")
        for k in list(_sense_hours):
            if k < cutoff:
                del _sense_hours[k]
        with open(SENSE_STATE_PATH, "w") as f:
            json.dump({"hours": _sense_hours, "pq": _pq_events[-50:]}, f)
    except OSError:
        pass


def sense_configured(test=False):
    s = config.get("sense") or {}
    if test:
        return bool(s.get("email") and s.get("password"))
    return bool(s.get("enabled") and s.get("email") and s.get("password"))


def sense_wanted():
    """Consumption source chosen in Settings: 'sense' (default) merges Sense
    into the live Home value; 'pvs' keeps the PVS6's own consumption."""
    return (config.get("sense") or {}).get("source", "sense") != "pvs"


def sense_missing():
    s = config.get("sense") or {}
    m = []
    if not s.get("enabled"):
        m.append("the 'Use Sense for home usage' checkbox")
    if not s.get("email"):
        m.append("email")
    if not s.get("password"):
        m.append("password")
    return m


def sense_public():
    _load_sense_state()
    today = datetime.now().strftime("%Y-%m-%dT")
    hourly = []
    for k in sorted(_sense_hours):
        if k.startswith(today):
            b = _sense_hours[k]
            hourly.append({"hour": k[11:13] + ":00", "total_kwh": round(b["total"], 3),
                           "devices": {n: round(v, 3) for n, v in
                                       sorted(b["devices"].items(), key=lambda x: -x[1])[:4]}})
    return {"ok": _sense["ok"], "configured": sense_configured(),
            "missing": sense_missing(),
            "error": _sense["error"], "ts": _sense["ts"],
            "home_w": _sense["home_w"], "solar_w": _sense["solar_w"],
            "devices": _sense["devices"],
            "devices_detail": _sense["devices_detail"],
            "voltage": _sense["voltage"], "hz": _sense["hz"],
            "daily_usage_kwh": _sense["daily_usage_kwh"],
            "daily_production_kwh": _sense["daily_production_kwh"],
            "periods": _sense.get("periods") or {},
            "devices_periods": _sense.get("devices_periods") or {},
            "hourly_today": hourly,
            "pq_events": list(reversed(_pq_events[-10:])),
            "billing": config.get("billing") or {},
            "mode": (config.get("sense") or {}).get("mode", "stream"),
            "stream_state": _stream_state["state"],
            "stream_error": _stream_state["error"],
            "source": (config.get("sense") or {}).get("source", "sense"),
            "has_info": bool((config.get("sense") or {}).get("email")
                             and (config.get("sense") or {}).get("password"))}


def _sense_periods():
    out = {}
    try:
        from sense_energy import Scale
        for label, sc in (("day", Scale.DAY), ("week", Scale.WEEK),
                          ("month", Scale.MONTH), ("cycle", Scale.CYCLE)):
            row = {}
            for key in ("consumption", "production", "production_pct",
                        "from_grid", "to_grid", "solar_powered"):
                try:
                    row[key] = round(float(_sense_client.get_stat(sc, key)), 3)
                except Exception:
                    row[key] = None
            out[label] = row
    except Exception:
        pass
    return out


def _sense_devices_periods():
    out = {}
    try:
        from sense_energy import Scale
        for d in _sense_client.devices:
            nm = d.name or ""
            if not nm:
                continue
            out[nm] = {label: round(float(d.energy_kwh.get(sc, 0) or 0), 3)
                       for label, sc in (("day", Scale.DAY), ("week", Scale.WEEK),
                                         ("month", Scale.MONTH), ("cycle", Scale.CYCLE))}
    except Exception:
        pass
    return out


# ---------------- Sense audit (v2.8) ----------------
# Sense's cloud API is read-only: nothing here can rename, merge, delete or
# retrain a device in Sense itself. The audit reviews what Sense reports,
# guesses what each detection really is from its draw signature, flags the
# problems (generic names, ghosts, split components, implausible labels),
# and keeps the user's own corrected labels locally in sense_audit.json.
# The actionable output is a checklist for the Sense app, where the actual
# rename/merge/delete controls live.

_sense_raw = {"ts": 0, "devices": []}


def _sense_raw_fetch(force=False):
    """Cache Sense's raw discovered-device list (id/name/icon + merge info).
    Best-effort: the unofficial library may not expose it on every account,
    and the audit works from trend data alone when it doesn't."""
    now = time.time()
    if not force and now - _sense_raw["ts"] < 600 and _sense_raw["devices"]:
        return _sense_raw["devices"]
    client = _sense_client or _stream_client
    if client is None or not hasattr(client, "get_discovered_device_data"):
        return _sense_raw["devices"]
    try:
        data = client.get_discovered_device_data()
        out = []
        for e in data or []:
            if not isinstance(e, dict):
                continue
            merged = e.get("merged_devices") or e.get("merged_device_ids") or []
            out.append({"id": str(e.get("id") or e.get("device_id") or ""),
                        "name": e.get("name") or "",
                        "icon": e.get("icon") or "",
                        "merged_count": len(merged) if isinstance(merged, list) else 0})
        if out:
            _sense_raw.update({"ts": now, "devices": out})
    except Exception:
        pass
    return _sense_raw["devices"]


def _audit_load():
    try:
        with open(SENSE_AUDIT_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {"labels": {}}
    except Exception:
        return {"labels": {}}


def _audit_save(d):
    try:
        with open(SENSE_AUDIT_PATH, "w") as f:
            json.dump(d, f, indent=1)
    except OSError:
        pass


_GENERIC_RE = re.compile(
    r"^(heat|motor|device|unknown|unnamed|light|lights|pump|fan|outlet|plug)"
    r"\s*\d*\s*\??$", re.I)

_AUDIT_CATEGORIES = [
    (("water heater",), "Water heater (large resistive load)"),
    (("heat pump", "furnace", "air handler", "hvac"), "HVAC component"),
    (("fridge", "refrigerator"), "Refrigerator — compressor cycles ~100–250 W"),
    (("freezer",), "Freezer — compressor cycles ~80–200 W"),
    (("dishwasher",), "Dishwasher — motor + heating phases"),
    (("washer", "washing"), "Washing machine — motor + spin phases"),
    (("dryer",), "Clothes dryer — heat (~3–5.5 kW) + motor"),
    (("oven", "range", "stove", "cooktop"), "Oven / range (resistive heat)"),
    (("microwave",), "Microwave — short ~1–1.6 kW bursts"),
    (("pool", "spa", "hot tub"), "Pool / spa equipment"),
    (("vehicle", "charger", " ev"), "EV / charger load"),
    (("air condition", " a/c", "ac unit"), "Air conditioner"),
]


def _audit_guess(name, icon, watts, day_kwh, month_kwh):
    """Best-effort identification from the draw signature. Returns a guess,
    the evidence behind it, and a confidence — always framed as a hypothesis
    to verify (ideally with the live ID test), never as a fact."""
    low = f"{name} {icon}".lower()
    if low.strip().startswith("always on"):
        return {"guess": "Always On aggregate — standby/vampire loads Sense can't separate",
                "basis": "Sense's own category", "confidence": "category"}
    if low.strip() == "other" or low.strip().startswith("other "):
        return {"guess": "Other — energy Sense has not attributed to any device",
                "basis": "Sense's own category", "confidence": "category"}
    for keys, label in _AUDIT_CATEGORIES:
        if any(k in low for k in keys):
            return {"guess": label, "basis": "Sense's name/icon category",
                    "confidence": "medium"}
    if watts and watts > 0:
        w = watts
        if w >= 3200:
            g = "Large resistive heat or big motor — dryer heat, oven, water heater, or EV charging"
        elif w >= 1800:
            g = "Oven element, AC compressor, pool pump, or a high space heater"
        elif w >= 900:
            g = "Microwave, toaster oven, coffee maker, hair dryer, dishwasher/washer heater, or space heater"
        elif w >= 450:
            g = "Dishwasher, washer, window AC, or a fridge defrost cycle"
        elif w >= 180:
            g = "TV / entertainment, desktop PC, a large fridge, or a washer motor"
        elif w >= 70:
            g = "Fridge/freezer compressor, ceiling fan, or a group of lights"
        elif w >= 15:
            g = "Lights, network gear, or electronics in active use"
        else:
            g = "Standby / vampire load"
        return {"guess": g, "basis": f"drawing {w:,.0f} W right now",
                "confidence": "medium" if w >= 450 else "low"}
    if month_kwh and month_kwh >= 20:
        return {"guess": "Runs a lot or nearly always — check HVAC, fridge/freezer, pool, or server/network gear",
                "basis": f"{month_kwh} kWh this month, but off right now", "confidence": "low"}
    if day_kwh and day_kwh > 0:
        return {"guess": "Intermittent load — catch it while it's on, or use the live ID test below",
                "basis": f"{day_kwh} kWh today, but off right now", "confidence": "low"}
    if month_kwh and month_kwh > 0:
        return {"guess": "Intermittent load — catch it while it's on, or use the live ID test below",
                "basis": f"{month_kwh} kWh this month, but off right now", "confidence": "low"}
    return {"guess": "No recent energy — possible ghost detection",
            "basis": "no energy today or this month", "confidence": "low"}


def _audit_cooccurrence():
    """Pairs of devices that draw in the same hours (from this dashboard's
    own hourly Sense accumulation, ~3 days). Co-running pairs that include a
    generically-named device are merge candidates: Sense often detects one
    appliance's heat and motor as two devices."""
    _load_sense_state()
    hours_by_dev = {}
    for key, b in _sense_hours.items():
        for nm, kwh in (b.get("devices") or {}).items():
            if kwh and kwh >= 0.02:
                hours_by_dev.setdefault(nm, set()).add(key)
    out = {}
    names = sorted(hours_by_dev)
    for i, a in enumerate(names):
        for bname in names[i + 1:]:
            both = len(hours_by_dev[a] & hours_by_dev[bname])
            if both >= 5 and (_GENERIC_RE.match(a.strip()) or _GENERIC_RE.match(bname.strip())):
                out.setdefault(a, []).append((bname, both))
                out.setdefault(bname, []).append((a, both))
    return out


def sense_audit():
    sv = sense_public()
    if not sv.get("configured"):
        return {"ok": False, "reason": "not_configured",
                "message": "Sense isn't set up yet — add your Sense account in Settings."}
    if not sv.get("ok"):
        return {"ok": False, "reason": "offline",
                "message": "Sense isn't connected right now: " + (sv.get("error") or "no data yet")}
    rate = float((config.get("billing") or {}).get("rate_usd") or 0)
    per = sv.get("devices_periods") or {}
    detail = {d.get("name") or "": d for d in sv.get("devices_detail") or []}
    raw = _sense_raw_fetch()
    raw_by_id = {r["id"]: r for r in raw if r["id"]}
    raw_by_name = {r["name"]: r for r in raw if r["name"]}
    labels = (_audit_load().get("labels") or {})
    totals = sv.get("periods") or {}
    total_month = (totals.get("month") or {}).get("consumption")
    names = set(per) | set(detail) | set(raw_by_name)
    cooc = _audit_cooccurrence()
    base_groups = {}
    for nm in names:
        base = re.sub(r"\s*\d+\s*$", "", nm.strip().lower())
        if base:
            base_groups.setdefault(base, []).append(nm)
    rows = []
    for nm in sorted(names):
        if not nm:
            continue
        p = per.get(nm) or {}
        d = detail.get(nm) or {}
        r = (raw_by_id.get(d.get("id") or "") or raw_by_name.get(nm) or {})
        month = p.get("month") or 0
        watts = d.get("watts") or 0
        icon = d.get("icon") or r.get("icon") or ""
        key = d.get("id") or r.get("id") or nm
        flags = []
        is_other = nm.strip().lower() == "other"
        is_ao = nm.strip().lower() == "always on"
        share = round(month / total_month * 100, 1) if total_month else None
        if is_other:
            flags.append({"code": "other", "severity": "warn" if (share or 0) >= 20 else "info",
                          "label": f"Unidentified energy — {share}% of this month" if share is not None else "Unidentified energy",
                          "advice": "This is everything Sense failed to attribute. Shrink it with smart plugs / dedicated circuits on the big undetected loads, and by working through the generic devices below."})
        elif is_ao:
            flags.append({"code": "always_on", "severity": "warn" if (share or 0) >= 15 else "info",
                          "label": f"Always On — {share}% of this month" if share is not None else "Always On aggregate",
                          "advice": "Standby/vampire load. A smart plug on the entertainment/network cluster shows exactly what makes it up."})
        else:
            if _GENERIC_RE.match(nm.strip()) or "unnamed" in nm.lower() or "unknown" in nm.lower():
                flags.append({"code": "generic", "severity": "warn",
                              "label": "Generic name — Sense detected something but doesn't know what it is",
                              "advice": "Identify it (live ID test below), then rename it in the Sense app with the appliance type + make/model. Renames feed Sense's training corpus."})
            if month == 0 and (p.get("week") or 0) == 0:
                flags.append({"code": "ghost", "severity": "warn",
                              "label": "No energy this month — ghost or removed appliance",
                              "advice": "If the appliance is gone (or never existed), delete this device in the Sense app: Devices → device → Manage → Delete."})
            elif 0 < month < 0.5:
                flags.append({"code": "rare", "severity": "info",
                              "label": "Barely used this month",
                              "advice": "Low-value detection — keep an eye on it, but don't spend effort here."})
            if share is not None and share >= 12:
                flags.append({"code": "top_load", "severity": "info",
                              "label": f"Major load — {share}% of the month",
                              "advice": "Loads this big are worth ground truth: a Sense-supported smart plug, or Dedicated Circuit Monitoring if it's 240 V / hard-wired."})
            if len(base_groups.get(re.sub(r"\s*\d+\s*$", "", nm.strip().lower()), [])) > 1:
                flags.append({"code": "duplicate", "severity": "info",
                              "label": "One of several similarly-named devices",
                              "advice": "Verify each one separately and rename descriptively (e.g. Kitchen Fridge vs Garage Fridge) in the Sense app."})
            for other_nm, hrs in cooc.get(nm, []):
                flags.append({"code": "merge", "severity": "warn",
                              "label": f"Often runs in the same hours as “{other_nm}” ({hrs} shared hours in the dashboard's recent hourly data)",
                              "advice": "If the two are components of one appliance (e.g. heat + motor), merge them in the Sense app: Devices → device → Manage → Merge Device."})
            low = nm.lower()
            if watts and watts > 600 and ("fridge" in low or "freezer" in low or "refrigerator" in low):
                flags.append({"code": "implausible", "severity": "warn",
                              "label": f"Draw doesn't match the name — {watts:,.0f} W is far above a fridge/freezer compressor (~100–250 W)",
                              "advice": "Likely mislabeled or a merged detection. Verify with the live ID test before renaming."})
            elif watts and watts > 300 and "light" in low:
                flags.append({"code": "implausible", "severity": "warn",
                              "label": f"Draw doesn't match the name — {watts:,.0f} W is a lot for lights",
                              "advice": "Verify with the live ID test — this may be a heating or motor load Sense misread."})
        rows.append({"key": key, "name": nm, "icon": icon,
                     "id": d.get("id") or r.get("id") or "",
                     "merged_count": r.get("merged_count") or 0,
                     "on": bool(d.get("on")), "watts": watts,
                     "day_kwh": p.get("day"), "week_kwh": p.get("week"),
                     "month_kwh": p.get("month"), "cycle_kwh": p.get("cycle"),
                     "month_cost": round(month * rate, 2) if rate else None,
                     "share_pct": share,
                     "guess": _audit_guess(nm, icon, watts, p.get("day"), month),
                     "flags": flags,
                     "label": labels.get(key) or labels.get(nm) or None})
    rows.sort(key=lambda x: -(x["month_kwh"] or 0))
    identified = sum((r["month_kwh"] or 0) for r in rows
                     if r["name"].strip().lower() not in ("other", "always on"))
    other_row = next((r for r in rows if r["name"].strip().lower() == "other"), None)
    ao_row = next((r for r in rows if r["name"].strip().lower() == "always on"), None)
    denom = total_month or (identified + (other_row["month_kwh"] or 0 if other_row else 0)
                            + (ao_row["month_kwh"] or 0 if ao_row else 0)) or 0
    checklist = []
    for r in rows:
        for f in r["flags"]:
            if f["code"] in ("other", "always_on"):
                continue
            checklist.append({"device": r["name"], "severity": f["severity"],
                              "action": f["label"], "advice": f["advice"]})
    checklist.sort(key=lambda x: 0 if x["severity"] == "warn" else 1)
    return {"ok": True, "generated": time.time(),
            "total_month_kwh": total_month,
            "identified_pct": round(identified / denom * 100, 1) if denom else None,
            "other_pct": round((other_row["month_kwh"] or 0) / denom * 100, 1) if denom and other_row else (0 if denom else None),
            "always_on_pct": round((ao_row["month_kwh"] or 0) / denom * 100, 1) if denom and ao_row else (0 if denom else None),
            "other_month_kwh": other_row["month_kwh"] if other_row else None,
            "always_on_month_kwh": ao_row["month_kwh"] if ao_row else None,
            "device_count": len([r for r in rows if r["name"].strip().lower() not in ("other", "always on")]),
            "generic_count": sum(1 for r in rows if any(f["code"] == "generic" for f in r["flags"])),
            "ghost_count": sum(1 for r in rows if any(f["code"] == "ghost" for f in r["flags"])),
            "rate_usd": rate,
            "devices": rows, "checklist": checklist[:20],
            "raw_count": len(raw)}


def sense_observe(sv):
    """Per-poll Sense bookkeeping: hourly energy accumulation + power-quality watch."""
    global _sense_obs_ts, _pq_last_ts
    _load_sense_state()
    if not sv.get("ok") or sv.get("home_w") is None:
        return
    now = time.time()
    last = _sense_obs_ts
    _sense_obs_ts = now
    if last and 0 < now - last <= 600:
        dt_h = (now - last) / 3600.0
        key = datetime.now().strftime("%Y-%m-%dT%H")
        b = _sense_hours.setdefault(key, {"total": 0.0, "devices": {}})
        b["total"] = round(b["total"] + sv["home_w"] / 1000.0 * dt_h, 4)
        for d in sv.get("devices_detail") or []:
            nm = d.get("name") or ""
            if nm and d.get("watts"):
                b["devices"][nm] = round(b["devices"].get(nm, 0.0) + d["watts"] / 1000.0 * dt_h, 4)
    volts = sv.get("voltage") or []
    hz = sv.get("hz")
    problems = [f"{v:.0f} V" for v in volts if v < 114 or v > 126]
    if hz is not None and (hz < 59.5 or hz > 60.5):
        problems.append(f"{hz:.2f} Hz")
    if problems and now - _pq_last_ts > 1800:
        _pq_last_ts = now
        ev = {"ts": now, "detail": "Power quality event: " + ", ".join(problems) +
              " (expected ~120 V · 60 Hz)"}
        _pq_events.append(ev)
        log_event("alert", ev["detail"])
    _save_sense_state()


def _sense_devices(with_today=False):
    return _sense_devices_from(_sense_client, with_today)


def _sense_devices_from(client, with_today=False):
    out = []
    Scale = None
    if with_today:
        try:
            from sense_energy import Scale as _Scale
            Scale = _Scale
        except Exception:
            Scale = None
    try:
        for d in client.devices:
            row = {"name": d.name or "", "icon": getattr(d, "icon", "") or "",
                   "id": str(getattr(d, "id", "") or ""),
                   "watts": round(float(d.power_w), 1), "on": bool(d.is_on)}
            if with_today and Scale is not None:
                try:
                    row["today_kwh"] = round(float(d.energy_kwh.get(Scale.DAY, 0) or 0), 3)
                except Exception:
                    pass
            out.append(row)
    except Exception:
        pass
    return sorted(out, key=lambda x: -x["watts"])


def sense_fetch(force=False, mfa_code=None, for_test=False):
    """Refresh Sense realtime values (cached ~30s). Returns sense_public()."""
    global _sense_client, _sense_trends_ts
    _sense["configured"] = sense_configured()
    if not (sense_configured() or (for_test and sense_configured(test=True))):
        _sense.update({"ok": False, "error": "", "home_w": None,
                       "solar_w": None, "devices": [], "devices_detail": []})
        return sense_public()
    now = time.time()
    stream_live = (_stream_state["state"] == "live" and _stream_state["ts"]
                   and now - _stream_state["ts"] < 15)
    if (not force and _sense["ok"] and _sense["ts"] and now - _sense["ts"] < 30
            and now - _sense_trends_ts <= 600):
        return sense_public()
    try:
        if _sense_client is None:
            try:
                from sense_energy import Senseable
            except ImportError:
                _sense.update({"ok": False, "ts": now, "error":
                               "Sense library not installed on this Mac — in Terminal run: pip3 install --user sense_energy"})
                return sense_public()
            _sense_client = Senseable()
            try:
                _sense_client.rate_limit = 30
            except Exception:
                pass
            try:
                _sense_client.authenticate(config["sense"]["email"],
                                           config["sense"]["password"])
            except Exception as e:
                if type(e).__name__ == "SenseMFARequiredException":
                    if mfa_code:
                        _sense_client.validate_mfa(mfa_code)
                    else:
                        _sense_client = None
                        _sense.update({"ok": False, "ts": now, "error":
                                       "Sense account needs a multi-factor code — enter the current code in Settings and press Test Sense connection right away."})
                        return sense_public()
                else:
                    raise
        if not stream_live:
            _sense_client.update_realtime()
            _sense.update({"ok": True, "error": "", "ts": now,
                           "home_w": round(float(_sense_client.active_power), 1),
                           "solar_w": round(float(_sense_client.active_solar_power), 1),
                           "devices": [str(d) for d in
                                       (getattr(_sense_client, "active_devices", None) or [])],
                           "devices_detail": _sense_devices(),
                           "voltage": [round(float(v), 1) for v in
                                       (getattr(_sense_client, "active_voltage", None) or [])],
                           "hz": getattr(_sense_client, "active_frequency", None)})
        if now - _sense_trends_ts > 600:
            try:
                _sense_client.update_trend_data()
                _sense_trends_ts = now
                _sense["daily_usage_kwh"] = round(float(_sense_client.daily_usage), 2)
                _sense["daily_production_kwh"] = round(float(_sense_client.daily_production), 2)
                if not stream_live:
                    _sense["devices_detail"] = _sense_devices(with_today=True)
                _sense["periods"] = _sense_periods()
                _sense["devices_periods"] = _sense_devices_periods()
                _sense_raw_fetch()
            except Exception:
                pass
    except Exception as e:
        _sense_client = None
        _sense.update({"ok": False, "ts": now, "error": str(e)[:220]})
    return sense_public()


# ---------------- Sense live stream ----------------

class _ModeChanged(Exception):
    pass


def _stream_apply():
    """Copy the stream client's latest realtime frame into the shared
    Sense snapshot (same fields sense_fetch sets when polling)."""
    c = _stream_client
    now = time.time()
    _sense.update({"ok": True, "error": "", "ts": now,
                   "home_w": round(float(c.active_power), 1),
                   "solar_w": round(float(c.active_solar_power), 1),
                   "devices": [str(d) for d in
                               (getattr(c, "active_devices", None) or [])],
                   "devices_detail": _sense_devices_from(c),
                   "voltage": [round(float(v), 1) for v in
                               (getattr(c, "active_voltage", None) or [])],
                   "hz": getattr(c, "active_frequency", None)})
    _stream_state.update({"state": "live", "ts": now, "error": ""})


def _grid_dir(grid_kw):
    return ("exporting" if grid_kw > 0.005 else
            "importing" if grid_kw < -0.005 else "balanced")


def _apply_sense_solar_fallback(sv):
    """When the PVS6 gateway is down, use Sense's solar reading (if Sense
    is configured and reporting) instead of freezing the last PVS6 value.

    Panel/lifetime data remain last-known PVS6 values and are flagged
    stale. Home usage follows the existing consumption-source setting:
    Sense when selected, otherwise the last PVS6 home/grid values are
    left untouched. Fallback history is recorded at most every 15
    minutes, and only when home usage is also coming from Sense, so the
    production/consumption graph does not mix a live solar value with a
    stale home value."""
    if not sense_configured() or not sv.get("ok") or sv.get("solar_w") is None:
        return False
    try:
        pv_kw = round(max(0.0, float(sv["solar_w"])) / 1000.0, 3)
    except (TypeError, ValueError):
        return False
    history_live = None
    with lock:
        if state.get("connected") or not state.get("consecutive_failures"):
            return False
        live = dict(state.get("live") or {})
        if live.get("pv_source") != "sense":
            live["pvs_pv_kw"] = live.get("pv_kw")
        live.setdefault("panels", [])
        live.setdefault("supervisor", {})
        live.setdefault("meters", {})
        live.setdefault("pv_lifetime_kwh", None)
        live.setdefault("home_lifetime_kwh", None)
        live.setdefault("net_lifetime_kwh", None)
        live.setdefault("pvs_time", None)
        live["pv_kw"] = pv_kw
        live["pv_source"] = "sense"
        live["solar_fallback"] = True
        live["devices_stale"] = True
        live["sense"] = sv
        if sense_wanted() and sv.get("home_w") is not None:
            try:
                home_kw = round(float(sv["home_w"]) / 1000.0, 3)
            except (TypeError, ValueError):
                home_kw = None
            if home_kw is not None:
                if live.get("home_source") != "sense":
                    live["pvs_home_kw"] = live.get("home_kw")
                    live["pvs_grid_kw"] = live.get("grid_kw")
                live["home_kw"] = home_kw
                live["home_source"] = "sense"
                live["grid_kw"] = round(live["pv_kw"] - live["home_kw"], 3)
                live["grid_dir"] = _grid_dir(live["grid_kw"])
                now = time.time()
                if now - state.get("last_fallback_history", 0) >= PVS_MIN_POLL_SECONDS:
                    state["last_fallback_history"] = now
                    history_live = dict(live)
        if live.get("home_kw") is None:
            live["home_kw"] = 0.0
            live["home_source"] = "unavailable"
        if live.get("grid_kw") is None:
            live["grid_kw"] = 0.0
            live["grid_dir"] = "balanced"
        state["live"] = live
    if history_live is not None:
        try:
            append_history(history_live)
        except OSError:
            pass
    return True


def _stream_push():
    """Merge the streamed Sense reading into the current live state and
    push it to any open browsers (rate-limited by the caller)."""
    sv = sense_public()
    sense_observe(sv)
    if not state.get("connected") and state.get("consecutive_failures"):
        _apply_sense_solar_fallback(sv)
    else:
        with lock:
            live = state.get("live")
            if live and sense_wanted() and sv.get("ok") and sv.get("home_w") is not None:
                live = dict(live)
                if live.get("home_source") != "sense":
                    live["pvs_home_kw"] = live.get("home_kw")
                    live["pvs_grid_kw"] = live.get("grid_kw")
                live["home_kw"] = round(sv["home_w"] / 1000.0, 3)
                live["grid_kw"] = round(live["pv_kw"] - live["home_kw"], 3)
                live["grid_dir"] = _grid_dir(live["grid_kw"])
                live["home_source"] = "sense"
                live["sense"] = sv
                state["live"] = live
    broadcast_status()


def sense_streamer():
    """When Settings -> Sense data mode is 'stream', hold Sense's realtime
    websocket open and apply frames as they arrive (~1s). Falls back to
    sense_fetch polling automatically whenever the stream is down."""
    global _stream_client
    backoff = 5
    while True:
        gen = None
        try:
            mode = (config.get("sense") or {}).get("mode", "stream")
            if mode != "stream" or not sense_configured():
                _stream_state.update({"state": "off", "error": ""})
                time.sleep(5)
                continue
            if _stream_client is None:
                try:
                    from sense_energy import Senseable
                except ImportError:
                    _stream_state.update(
                        {"state": "error",
                         "error": "Sense library not installed on this Mac — in Terminal run: pip3 install --user sense_energy"})
                    time.sleep(60)
                    continue
                _stream_client = Senseable()
                try:
                    _stream_client.authenticate(config["sense"]["email"],
                                                config["sense"]["password"])
                except Exception as e:
                    _stream_client = None
                    if type(e).__name__ == "SenseMFARequiredException":
                        _stream_state.update(
                            {"state": "error",
                             "error": "Sense live stream needs a multi-factor sign-in — use Test Sense connection in Settings once, or switch the Sense data mode to Polling."})
                    else:
                        _stream_state.update({"state": "error", "error": str(e)[:220]})
                    time.sleep(120)
                    continue
            _stream_state.update({"state": "connecting", "error": ""})
            gen = _stream_client.get_realtime_stream()
            last_push = 0.0
            for _frame in gen:
                backoff = 5
                _stream_apply()
                now = time.time()
                if now - last_push >= 1.0:
                    last_push = now
                    _stream_push()
                mode = (config.get("sense") or {}).get("mode", "stream")
                if mode != "stream" or not sense_configured():
                    raise _ModeChanged()
            _stream_state.update({"state": "reconnecting"})
        except _ModeChanged:
            pass
        except Exception as e:
            if type(e).__name__ == "SenseAuthenticationException" and _stream_client is not None:
                try:
                    _stream_client.renew_auth()
                except Exception:
                    _stream_client = None
            _stream_state.update({"state": "reconnecting", "error": str(e)[:160]})
            time.sleep(backoff)
            backoff = min(60, backoff * 2)
        finally:
            if gen is not None:
                try:
                    gen.close()
                except Exception:
                    pass


# ---------------- solar forecast (Forecast.Solar) ----------------

_fc_cache = {"key": None, "ts": 0, "data": None}
_geo_cache = {}


def _ssl_context():
    # Prefer certifi's CA bundle when available (requests installs it, and so
    # does the Sense stack); macOS Python otherwise often has no CA bundle at
    # all, which makes every verified HTTPS call fail.
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_bytes(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": "pvs6-dashboard/2.5"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
            return r.read()
    except urllib.error.URLError as e:
        if "CERTIFICATE_VERIFY_FAILED" not in str(e):
            raise
        # Last resort for public, read-only endpoints (forecast data, the
        # dashboard's own background image): fetch unverified rather than
        # breaking the feature on a Mac with no CA bundle.
        log_event("info", f"TLS verify failed for {url.split('/')[2]} — retried unverified (no CA bundle on this Mac)")
        with urllib.request.urlopen(req, timeout=timeout,
                                     context=ssl._create_unverified_context()) as r:
            return r.read()


def _http_json(url, timeout=12):
    return json.loads(_http_bytes(url, timeout=timeout).decode("utf-8"))


def _geocode(zip5):
    if zip5 in _geo_cache:
        return _geo_cache[zip5]
    d = _http_json(f"https://api.zippopotam.us/us/{zip5}")
    p = (d.get("places") or [{}])[0]
    out = {"lat": float(p["latitude"]), "lon": float(p["longitude"]),
           "place": p.get("place name", ""), "state": p.get("state abbreviation", "")}
    _geo_cache[zip5] = out
    return out


def _om_daily(lat, lon):
    """Open-Meteo (free, no key): forecast solar radiation summed per local
    day for the next 16 days -> {date: kWh/m^2}. Used to extend the forecast
    to a week/month beyond Forecast.Solar's 2-day horizon."""
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}"
           "&hourly=shortwave_radiation&forecast_days=16&timezone=auto")
    d = None
    last_err = None
    for attempt in range(3):  # Open-Meteo throttles bursts with 429s; back off
        try:
            d = _http_json(url)
            break
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    if d is None:
        raise last_err
    h = d.get("hourly") or {}
    out = {}
    for t, v in zip(h.get("time") or [], h.get("shortwave_radiation") or []):
        if v:
            out[t[:10]] = out.get(t[:10], 0.0) + v / 1000.0
    return {k: round(v, 3) for k, v in out.items()}


def _fc_hist_load():
    try:
        with open(FC_HISTORY_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _fc_hist_save(d):
    try:
        with open(FC_HISTORY_PATH, "w") as f:
            json.dump(d, f)
    except Exception:
        pass


def record_forecasts(out_days):
    """Snapshot Forecast.Solar's day totals so forecast-vs-actual can be
    tracked over time. Per date keep two entries: 'ahead' = the latest
    capture made BEFORE that date (the day-ahead forecast — the honest one
    to grade against), and 'same' = the earliest capture made ON the date
    (fallback when no day-ahead capture exists)."""
    if not out_days:
        return
    today = datetime.now().strftime("%Y-%m-%d")
    hist = _fc_hist_load()
    changed = False
    for d in out_days:
        date = d.get("date")
        kwh = d.get("total_kwh")
        if not date or kwh is None:
            continue
        e = hist.setdefault(date, {})
        if today < date:
            if e.get("ahead_on") is None or today > e["ahead_on"]:
                e["ahead"] = kwh
                e["ahead_on"] = today
                changed = True
        elif today == date and "same" not in e:
            e["same"] = kwh
            e["same_on"] = today
            changed = True
    if changed:
        _fc_hist_save(hist)


def forecast_vs_actual(days=10):
    """Last `days` days of forecast vs actual production. Forecasts come
    from the snapshots recorded by record_forecasts (nothing is backfilled
    or invented: days before tracking started simply have no forecast).
    Actuals are the PVS6 lifetime-counter deltas per day, same as History."""
    hist = _fc_hist_load()
    today = datetime.now().date()
    start = today - timedelta(days=days - 1)
    recs = read_history()
    actual = {}
    if recs:
        for d in daily_totals(recs, datetime.combine(start, datetime.min.time()),
                              datetime.now()):
            actual[d["date"]] = d["generated_kwh"]
    rows = []
    for i in range(days):
        ds = (start + timedelta(days=i)).isoformat()
        e = hist.get(ds) or {}
        fc = e.get("ahead")
        kind = "day-ahead" if fc is not None else None
        if fc is None:
            fc = e.get("same")
            kind = "same-day" if fc is not None else None
        rows.append({"date": ds, "forecast_kwh": fc, "forecast_kind": kind,
                     "actual_kwh": actual.get(ds),
                     "today": ds == today.isoformat()})
    return {"rows": rows,
            "tracking_since": min(hist.keys()) if hist else None}


def get_forecast():
    """Expected production from Forecast.Solar (free, no key) for the ZIP in
    Settings. Cached 30 minutes; serves the last good result if a fetch fails."""
    fc = config.get("forecast") or {}
    zip5 = str(fc.get("zip") or "").strip()
    if not (len(zip5) == 5 and zip5.isdigit()):
        return {"ok": False, "error": "no_zip",
                "message": "Add your ZIP code in Settings → Solar forecast to turn on the forecast."}
    kwp = system_specs()["capacity_kw"]
    if kwp <= 0:
        return {"ok": False, "error": "no_capacity",
                "message": "Set your system size in Settings → Connection (system size in kW, or panel watts + expected panels) to turn on the forecast."}
    try:
        tilt = float(fc.get("tilt") or 35)
    except Exception:
        tilt = 35.0
    try:
        az_compass = float(fc.get("azimuth") or 180)
    except Exception:
        az_compass = 180.0
    key = f"{zip5}|{tilt}|{az_compass}|{kwp}"
    now = time.time()
    if _fc_cache["key"] == key and _fc_cache["data"] and now - _fc_cache["ts"] < 1800:
        return _fc_cache["data"]
    try:
        g = _geocode(zip5)
        az_api = az_compass - 180.0  # Forecast.Solar azimuth: 0 = south, -90 = east, 90 = west
        url = (f"https://api.forecast.solar/estimate/{g['lat']}/{g['lon']}"
               f"/{tilt:g}/{az_api:g}/{kwp:g}")
        d = _http_json(url)
        res = d.get("result") or {}
        watts = res.get("watts") or {}
        wh_period = res.get("watt_hours_period") or {}
        wh_day = res.get("watt_hours_day") or {}

        def to_ts(s):
            return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M:%S"))

        by_day = {}
        for s, w in watts.items():
            by_day.setdefault(s[:10], []).append(
                {"ts": to_ts(s), "w": w, "wh": wh_period.get(s)})
        out_days = []
        for date in sorted(by_day):
            pts = sorted(by_day[date], key=lambda x: x["ts"])
            peak = max(pts, key=lambda x: x["w"]) if pts else {"w": 0, "ts": None}
            out_days.append({"date": date,
                             "total_kwh": round((wh_day.get(date) or 0) / 1000.0, 2),
                             "peak_w": peak["w"], "peak_ts": peak["ts"],
                             "points": pts})
        today_str = datetime.now().strftime("%Y-%m-%d")
        expected_now = None
        remaining = None
        for dday in out_days:
            if dday["date"] == today_str:
                pts = dday["points"]
                for i in range(len(pts) - 1):
                    a, b = pts[i], pts[i + 1]
                    if a["ts"] <= now <= b["ts"] and b["ts"] > a["ts"]:
                        expected_now = round(a["w"] + (b["w"] - a["w"]) * (now - a["ts"]) / (b["ts"] - a["ts"]))
                        break
                if expected_now is None and pts:
                    expected_now = pts[-1]["w"] if now > pts[-1]["ts"] else pts[0]["w"]
                elapsed = sum(v for s, v in wh_period.items()
                              if s[:10] == today_str and to_ts(s) <= now) / 1000.0
                remaining = round(max(0.0, dday["total_kwh"] - elapsed), 2)
        record_forecasts(out_days)
        # week + month: Forecast.Solar covers today/tomorrow precisely; days
        # beyond that are estimated from Open-Meteo radiation, scaled by the
        # ratio between the two services for today (fallback: tomorrow, then
        # a plain system-efficiency factor).
        week = None
        month = None
        try:
            om = _om_daily(g["lat"], g["lon"])
            fs_by_date = {d["date"]: d["total_kwh"] for d in out_days}
            # Physics estimate for the days Forecast.Solar doesn't cover:
            # radiation (kWh/m^2) x system size (kWp) x performance ratio.
            # (A ratio calibration against Forecast.Solar's today was tried
            # and dropped: the two weather models disagree too much on cloudy
            # days, which blew the scaling factor up.)
            factor = kwp * 0.85
            base = datetime.now().date()
            week = []
            for i in range(7):
                ds = (base + timedelta(days=i)).strftime("%Y-%m-%d")
                if ds in fs_by_date:
                    week.append({"date": ds, "kwh": fs_by_date[ds], "source": "solar"})
                elif om.get(ds):
                    week.append({"date": ds, "kwh": round(om[ds] * factor, 2), "source": "estimate"})
            if len(week) < 3:
                week = None
            first = base.replace(day=1)
            nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            actuals = {}
            try:
                for row in daily_totals(read_history(),
                                        datetime(first.year, first.month, 1),
                                        datetime(nxt.year, nxt.month, 1)):
                    actuals[row["date"]] = row["generated_kwh"]
            except Exception:
                pass
            horizon_vals = []
            cur2 = first
            while cur2 < nxt:
                ds2 = cur2.strftime("%Y-%m-%d")
                if ds2 >= today_str:
                    if ds2 in fs_by_date:
                        horizon_vals.append(fs_by_date[ds2])
                    elif om.get(ds2):
                        horizon_vals.append(round(om[ds2] * factor, 2))
                cur2 += timedelta(days=1)
            typical = round(sum(horizon_vals) / len(horizon_vals), 2) if horizon_vals else None
            mdays = []
            m = {"actual_kwh": 0.0, "forecast_kwh": 0.0, "typical_kwh": 0.0, "total_kwh": 0.0}
            cur = first
            while cur < nxt:
                ds = cur.strftime("%Y-%m-%d")
                if ds < today_str:
                    v = actuals.get(ds)
                    row = {"date": ds, "kwh": v, "kind": "actual"}
                    if v:
                        m["actual_kwh"] += v
                elif ds in fs_by_date:
                    row = {"date": ds, "kwh": fs_by_date[ds], "kind": "forecast"}
                    m["forecast_kwh"] += row["kwh"]
                elif om.get(ds):
                    row = {"date": ds, "kwh": round(om[ds] * factor, 2), "kind": "estimate"}
                    m["forecast_kwh"] += row["kwh"]
                elif typical:
                    row = {"date": ds, "kwh": typical, "kind": "typical"}
                    m["typical_kwh"] += typical
                else:
                    row = {"date": ds, "kwh": None, "kind": "nodata"}
                if row["kwh"]:
                    m["total_kwh"] += row["kwh"]
                mdays.append(row)
                cur += timedelta(days=1)
            month = {"days": mdays,
                     "actual_kwh": round(m["actual_kwh"], 2),
                     "forecast_kwh": round(m["forecast_kwh"], 2),
                     "typical_kwh": round(m["typical_kwh"], 2),
                     "total_kwh": round(m["total_kwh"], 2)}
        except Exception:
            week = None
            month = None
        data = {"ok": True, "zip": zip5, "place": g["place"], "state": g["state"],
                "lat": g["lat"], "lon": g["lon"], "tilt": tilt, "azimuth": az_compass,
                "kwp": kwp, "fetched": now, "days": out_days,
                "expected_now_w": expected_now, "remaining_today_kwh": remaining,
                "week": week, "month": month}
        _fc_cache.update({"key": key, "ts": now, "data": data})
        return data
    except Exception as e:
        if _fc_cache["key"] == key and _fc_cache["data"]:
            stale = dict(_fc_cache["data"])
            stale["stale"] = True
            return stale
        return {"ok": False, "error": "fetch_failed",
                "message": f"Forecast unavailable right now: {str(e)[:160]}"}


# ---------------- polling ----------------

_client = None

def get_client():
    global _client
    if _client is None or _client.host != config["host"] or _client.serial != config["serial"]:
        _client = PVS(config["host"], config["serial"])
    return _client


def effective_poll_seconds():
    try:
        configured_s = int(config.get("poll_seconds", 60))
    except (TypeError, ValueError):
        configured_s = 60
    return max(PVS_MIN_POLL_SECONDS, configured_s)


def poll_once(manual=False):
    if not configured():
        return False
    if time.time() < state.get("next_poll_after", 0):
        # Cooling down (gentle cadence or failure backoff). Manual refresh
        # and Settings saves respect this too: the point is to leave the
        # gateway alone, whoever is asking.
        return False
    if not poll_lock.acquire(blocking=False):
        return False
    t0 = time.time()
    try:
        live = get_client().fetch_all()
        live["pv_source"] = "pvs"
        live["solar_fallback"] = False
        sv = sense_fetch()
        live["sense"] = sv
        sense_observe(sv)
        if sense_wanted() and sv.get("ok") and sv.get("home_w") is not None:
            live["pvs_home_kw"] = live["home_kw"]
            live["pvs_grid_kw"] = live["grid_kw"]
            live["home_kw"] = round(sv["home_w"] / 1000.0, 3)
            live["grid_kw"] = round(live["pv_kw"] - live["home_kw"], 3)
            live["grid_dir"] = ("exporting" if live["grid_kw"] > 0.005 else
                                ("importing" if live["grid_kw"] < -0.005 else "balanced"))
            live["home_source"] = "sense"
        else:
            live["home_source"] = "pvs"
        with lock:
            state["live"] = live
            state["connected"] = True
            state["last_poll"] = state["last_success"] = time.time()
            state["last_error"] = ""
            state["poll_count"] += 1
            state["consecutive_failures"] = 0
            state["last_fallback_history"] = 0
            state["next_poll_after"] = time.time() + effective_poll_seconds()
            state["last_latency_ms"] = round((time.time() - t0) * 1000)
        append_history(live)
        evaluate_alerts(live)
        broadcast_status()
        return True
    except Exception as e:
        # Keep the client (and its session) instead of discarding it:
        # resetting it made every retry start with a fresh login, which
        # is exactly the repeated-login pattern this build avoids. The
        # backoff below spaces attempts out: 15 min, 30 min, then hourly.
        with lock:
            state["connected"] = False
            state["last_error"] = str(e)[:300]
            state["last_poll"] = time.time()
            state["poll_failures"] += 1
            state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
            idx = min(state["consecutive_failures"] - 1,
                      len(PVS_FAILURE_BACKOFF) - 1)
            state["next_poll_after"] = time.time() + PVS_FAILURE_BACKOFF[idx]
        log_event("error", f"poll failed: {e}")
        # Gateway is down: if Sense is configured, keep solar (and, when
        # selected, home/grid) live from Sense instead of freezing the
        # last PVS6 reading. This also covers Sense polling mode, where
        # there is no stream push to apply the fallback.
        sv = sense_fetch()
        sense_observe(sv)
        _apply_sense_solar_fallback(sv)
        evaluate_alerts(None)
        broadcast_status()
        return False
    finally:
        poll_lock.release()


def poller():
    prune_history()
    while True:
        poll_once()
        # Sleep until the next allowed attempt. An open tab no longer
        # tightens the PVS6 cadence at all; Sense still streams live.
        wait = state.get("next_poll_after", 0) - time.time()
        if wait <= 0:
            wait = effective_poll_seconds()
        time.sleep(max(10, min(wait, 3600)))


def test_connection():
    t0 = time.time()
    wait = state.get("next_poll_after", 0) - time.time()
    if wait > 0 and state.get("consecutive_failures"):
        return {"ok": False, "latency_ms": 0,
                "error": f"PVS6 cooldown after failed polls — next attempt in {int(wait // 60) + 1} min (gentle polling)"}
    try:
        live = get_client().fetch_all(force_devices=True)
        return {"ok": True, "latency_ms": round((time.time() - t0) * 1000),
                "panels": len(live["panels"]), "pv_kw": live["pv_kw"],
                "supervisor": live["supervisor"]}
    except Exception as e:
        return {"ok": False, "latency_ms": round((time.time() - t0) * 1000), "error": str(e)[:300]}


def health():
    recs_count = 0
    size = 0
    try:
        size = os.path.getsize(HISTORY_PATH)
        with open(HISTORY_PATH) as f:
            recs_count = sum(1 for _ in f)
    except OSError:
        pass
    return {"uptime_s": round(time.time() - STARTED), "configured": configured(),
            "connected": state["connected"], "host": config["host"],
            "poll_count": state["poll_count"], "poll_failures": state["poll_failures"],
            "last_poll": state["last_poll"], "last_success": state["last_success"],
            "last_error": state["last_error"], "last_latency_ms": state["last_latency_ms"],
            "history_records": recs_count, "history_bytes": size,
            "active_alerts": len(state["active_alerts"]),
            "consecutive_failures": state.get("consecutive_failures", 0),
            "next_poll_after": state.get("next_poll_after") or None,
            "sense_ok": _sense["ok"], "version": "2.9.4"}


# ---------------- HTTP ----------------

def public_config():
    c = json.loads(json.dumps(config))
    c["serial_set"] = bool(c.pop("serial", ""))
    if c.get("email"):
        c["email"]["password_set"] = bool(c["email"].pop("password", ""))
    if c.get("sense"):
        c["sense"]["password_set"] = bool(c["sense"].pop("password", ""))
    return c


def redact_export():
    c = public_config()
    c.pop("serial_set", None)
    return c


SEASON_URLS = {
    "season-summer.jpg": "https://muse.ai/files/492727457255722/1139953655663803/vnksfwryve8hixwpn7zceq5j/season-summer.jpg",
    "season-spring.jpg": "https://muse.ai/files/492727457255722/1577587917503489/xulqdwd50fhase8pqu309xk3/season-spring.jpg",
    "season-fall.jpg": "https://muse.ai/files/492727457255722/1127748809970215/zyq3l6wtunq8q3eb8yfip9cx/season-fall.jpg",
    "season-winter.jpg": "https://muse.ai/files/492727457255722/1552866396647380/6zv6xlxu1xpzejpd6pqirqes/season-winter.jpg",
}
SEASON_PATHS = ("/season-spring.jpg", "/season-summer.jpg",
                "/season-fall.jpg", "/season-winter.jpg")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ensure_bg(self):
        p = os.path.join(STATIC, "fusion-bg.jpg")
        if os.path.exists(p):
            return
        try:
            data = _http_bytes("https://muse.ai/files/492727457255722/1469355671991922/vof0r69ad7gonse3eql85ylc/solar-plasma-enhanced.jpg", timeout=12)
            if len(data) > 10000:
                with open(p, "wb") as f:
                    f.write(data)
        except Exception:
            pass

    def _ensure_seasons(self):
        for name, url in SEASON_URLS.items():
            p = os.path.join(STATIC, name)
            if os.path.exists(p):
                continue
            try:
                data = _http_bytes(url, timeout=20)
                if len(data) > 10000:
                    with open(p, "wb") as f:
                        f.write(data)
            except Exception:
                pass
    def _file(self, name, ctype):
        try:
            with open(os.path.join(STATIC, name), "rb") as f:
                body = f.read()
        except FileNotFoundError:
            return self._json({"error": "missing file"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream(self):
        self.close_connection = True
        q = stream_subscribe()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            self.wfile.write(("data: " + json.dumps(build_status()) + "\n\n").encode())
            self.wfile.flush()
            while True:
                try:
                    payload = q.get(timeout=20)
                except queue.Empty:
                    payload = ": ping\n\n"
                self.wfile.write(payload.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stream_unsubscribe(q)

    def do_GET(self):
        path = self.path
        if path in ("/", "/index.html"):
            return self._file("index.html", "text/html")
        if path == "/app.js":
            return self._file("app.js", "application/javascript")
        if path == "/style.css":
            return self._file("style.css", "text/css")
        if path == "/fusion-bg.jpg":
            self._ensure_bg()
            return self._file("fusion-bg.jpg", "image/jpeg")
        if path in SEASON_PATHS:
            self._ensure_seasons()
            return self._file(path[1:], "image/jpeg")
        if path == "/api/stream":
            return self._stream()
        if path == "/api/status":
            return self._json(build_status())
        if path == "/api/live":
            return self._json({"live": state["live"], "connected": state["connected"],
                               "last_poll": state["last_poll"], "last_error": state["last_error"],
                               "alerts": list(state["active_alerts"].values())})
        if path.startswith("/api/history"):
            period = "day"
            if "period=" in path:
                period = path.split("period=")[1].split("&")[0]
            s, e = period_bounds(period)
            recs = read_history()
            pts = [r for r in recs if s.timestamp() <= r["ts"] <= e.timestamp()]
            step = max(1, len(pts) // 600)
            series = [{"ts": r["ts"], "pv_kw": r["pv_kw"], "home_kw": r["home_kw"],
                       "grid_kw": r["grid_kw"]} for r in pts[::step]]
            return self._json({"period": period, "summary": summarize(recs, s, e),
                               "series": series, "daily": daily_totals(recs, s, e)})
        if path == "/api/devices":
            return self._json(devices_view())
        if path == "/api/alerts":
            return self._json({"active": list(state["active_alerts"].values()),
                               "recent": recent_alerts()})
        if path == "/api/logs":
            return self._json({"logs": logs[-150:][::-1]})
        if path == "/api/health":
            return self._json(health())
        if path == "/api/forecast":
            return self._json(get_forecast())
        if path == "/api/forecast-actual":
            return self._json(forecast_vs_actual())
        if path == "/api/sense-audit":
            return self._json(sense_audit())
        if path == "/api/config":
            return self._json(public_config())
        if path == "/api/config/export":
            return self._json(redact_export())
        if path.startswith("/api/export.csv"):
            return self._csv()
        return self._json({"error": "not found"}, 404)

    def _csv(self):
        recs = read_history()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["timestamp_iso", "pv_kw", "home_kw", "grid_kw",
                    "pv_lifetime_kwh", "home_lifetime_kwh", "net_lifetime_kwh"])
        for r in recs:
            w.writerow([datetime.fromtimestamp(r["ts"]).isoformat(), r.get("pv_kw"),
                        r.get("home_kw"), r.get("grid_kw"), r.get("pv_lifetime_kwh"),
                        r.get("home_lifetime_kwh"), r.get("net_lifetime_kwh")])
        body = buf.getvalue().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/csv")
        self.send_header("Content-Disposition", "attachment; filename=pvs6-history.csv")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            data = {}
        if self.path == "/api/config":
            global _client
            old_host, old_serial = config.get("host"), config.get("serial")
            keep_serial = config.get("serial")
            keep_pw = config["email"].get("password")
            keep_sense_pw = (config.get("sense") or {}).get("password")
            deep_merge(config, data)
            if not data.get("serial"):
                config["serial"] = keep_serial
            if not (data.get("email") or {}).get("password"):
                config["email"]["password"] = keep_pw
            if not (data.get("sense") or {}).get("password"):
                config["sense"]["password"] = keep_sense_pw
            save_config_file()
            if config.get("host") != old_host or config.get("serial") != old_serial:
                _client = None
                state["consecutive_failures"] = 0
                state["next_poll_after"] = 0
            log_event("info", "settings saved")
            ok = poll_once(manual=True)
            return self._json({"ok": True, "connected": state["connected"],
                               "polled": ok,
                               "next_poll_after": state.get("next_poll_after") or None,
                               "last_error": state["last_error"]})
        if self.path == "/api/config/import":
            keep_serial = config.get("serial")
            deep_merge(config, data)
            if not data.get("serial"):
                config["serial"] = keep_serial
            save_config_file()
            log_event("info", "configuration imported")
            return self._json({"ok": True})
        if self.path == "/api/refresh":
            ok = poll_once(manual=True)
            return self._json({"ok": ok, "connected": state["connected"],
                               "next_poll_after": state.get("next_poll_after") or None,
                               "last_error": state["last_error"], "live": state["live"]})
        if self.path == "/api/test":
            return self._json(test_connection())
        if self.path == "/api/sense-audit/label":
            key = str(data.get("key") or "").strip()
            if not key:
                return self._json({"ok": False, "error": "missing key"})
            d = _audit_load()
            labels = d.setdefault("labels", {})
            lab = {"label": str(data.get("label") or "")[:80],
                   "sense_name": str(data.get("sense_name") or "")[:80],
                   "action": str(data.get("action") or "")[:40],
                   "notes": str(data.get("notes") or "")[:300],
                   "verified": bool(data.get("verified")),
                   "updated": time.time()}
            if lab["label"] or lab["action"] or lab["notes"]:
                labels[key] = lab
            else:
                labels.pop(key, None)
            _audit_save(d)
            return self._json({"ok": True, "labels": labels})
        if self.path == "/api/sense-audit/refresh":
            sense_fetch(force=True)
            _sense_raw_fetch(force=True)
            return self._json(sense_audit())
        if self.path == "/api/test-sense":
            sv = sense_fetch(force=True, mfa_code=(data.get("mfa_code") or None),
                             for_test=True)
            return self._json({"ok": sv["ok"], "home_w": sv["home_w"],
                               "solar_w": sv["solar_w"], "error": sv["error"],
                               "configured": sv["configured"],
                               "missing": sv.get("missing", [])})
        if self.path == "/api/rebuild":
            removed = prune_history()
            recs = read_history()
            s, e = period_bounds("day")
            return self._json({"ok": True, "records": len(recs), "pruned": removed,
                               "today": summarize(recs, s, e)})
        if self.path == "/api/test-webhook":
            url = config.get("webhook_url") or config.get("ha_webhook_url")
            if not url:
                return self._json({"ok": False, "error": "no webhook URL configured"})
            try:
                payload = {"event": "pvs6_test", "text": "PVS6 dashboard webhook test"}
                req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10)
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]})
        if self.path == "/api/test-email":
            try:
                send_email("PVS6 dashboard test", "This is a test email from your local PVS6 dashboard.")
                return self._json({"ok": True})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)[:200]})
        return self._json({"error": "not found"}, 404)


def devices_view():
    live = state["live"]
    recs = read_history()
    s, e = period_bounds("day")
    today = [r for r in recs if s.timestamp() <= r["ts"] <= e.timestamp() and r.get("panels")]
    first = today[0]["panels"] if today else []
    first_map = {p["s"]: p.get("l") for p in first}
    panels = []
    if live:
        lifs = [p["lifetime_kwh"] or 0 for p in live["panels"]]
        avg = sum(lifs) / len(lifs) if lifs else 0
        total_today = 0.0
        contrib = {}
        for p in live["panels"]:
            base = first_map.get(p["serial"])
            c = round((p["lifetime_kwh"] or 0) - base, 3) if base is not None and p["lifetime_kwh"] is not None else None
            contrib[p["serial"]] = c
            if c:
                total_today += c
        ratio = float(config["alerts"].get("underperform_ratio", 0.88))
        for i, p in enumerate(live["panels"]):
            c = contrib[p["serial"]]
            flags = []
            if avg and (p["lifetime_kwh"] or 0) < avg * ratio:
                flags.append("underperforming (lifetime)")
            ls = panel_last_seen_epoch(p["last_seen"])
            if live["pv_kw"] > 0.3 and live.get("pvs_time") and ls and live["pvs_time"] - ls > 2700:
                flags.append("stale data")
            if live["pv_kw"] > 0.3 and p["state"] != "working":
                flags.append(f"state: {p['state']}")
            panels.append({**p, "label": f"Panel {i + 1}", "today_kwh": c,
                           "share_pct": round(c / total_today * 100, 1) if c and total_today else None,
                           "vs_avg_pct": round((p["lifetime_kwh"] or 0) / avg * 100, 1) if avg else None,
                           "flags": flags})
    return {"live": live, "panels": panels,
            "expected": int(config.get("expected_panels") or 0),
            "missing": max(0, int(config.get("expected_panels") or 0) - len(panels))}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return  # browser closed/refreshed a connection (e.g. the live stream) — benign
        super().handle_error(request, client_address)


if __name__ == "__main__":
    load_config()
    log_event("info", f"Energy Dashboard v2.9.4 (gentle PVS6 polling + Sense solar fallback when gateway is down) starting on port {PORT}")
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=sense_streamer, daemon=True).start()
    print(f"Energy Dashboard running at http://127.0.0.1:{PORT}")
    try:
        _s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _s.connect(("10.255.255.255", 1))
        _lan_ip = _s.getsockname()[0]
        _s.close()
        print(f"On your home network (phone/tablet): http://{_lan_ip}:{PORT}")
    except Exception:
        pass
    print("Leave this window open while you use the dashboard. Ctrl+C to stop.")
    Server(("0.0.0.0", PORT), Handler).serve_forever()
