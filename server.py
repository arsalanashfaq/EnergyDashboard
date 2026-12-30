#!/usr/bin/env python3
"""Energy Dashboard — runs on your Mac, talks directly to your SunPower PVS6.

Python 3 standard library only. Your PVS6 serial stays on this Mac in
config.json (chmod 600); it is used only to log in to your own PVS6 on your
home network (user ssm_owner, password = last 5 chars of the serial).
"""
import base64
import hashlib
import calendar as cal
import csv
import io
import json
import math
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
FC_CACHE_PATH = os.path.join(BASE, "forecast_cache.json")
GEO_CACHE_PATH = os.path.join(BASE, "geocode_cache.json")
LOG_PATH = os.path.join(BASE, "collector.log")
STATIC = os.path.join(BASE, "static")
PORT = int(os.environ.get("PVS_DASH_PORT", "8765"))
STARTED = time.time()

DEFAULTS = {
    "host": "", "serial": "", "poll_seconds": 60,
    "pvs_connection_mode": "poll", "pvs_ws_port": 9002,
    "pvs_night_quiet": True,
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
    "backfill": {"enabled": False, "sunstrong_username": "",
                 "sunstrong_password": "", "site_key": "", "timezone": ""},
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
_history_lock = threading.Lock()  # append_history vs backfill merge rewrite
state = {"connected": False, "last_poll": None, "last_success": None,
         "last_error": "", "live": None, "poll_count": 0, "poll_failures": 0,
         "consecutive_failures": 0, "next_poll_after": 0,
         "last_fallback_history": 0, "last_ws_history": 0,
         "ws_state": "off", "ws_last_message": None,
         "ws_next_retry": None, "ws_messages": 0,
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


# ---------------- PVS6 night quiet hours (v2.9.24) ----------------
# Sunset -> sunrise the gateway rests: no polling, no WebSocket
# connect/reconnect/telemetry-enable, no device-list fetch. Sense keeps
# home/grid live. Sunrise/sunset are computed (NOAA algorithm, stdlib
# only) from the configured forecast ZIP's coordinates — geocode cache
# first, then a zippopotam lookup for that ZIP. Only when no ZIP/coords
# are available does a fixed 18:00-07:00 local window apply, and that
# fallback is logged and shown in Settings. Quiet starts 30 min after
# sunset and ends 30 min before sunrise (twilight production is
# negligible). State is computed from the clock, never stored, so it
# survives restarts and handles DST/date rollover.

NQ_BUFFER_SECONDS = 1800
NQ_FALLBACK_START = (18, 0)   # local, only when no ZIP coords
NQ_FALLBACK_END = (7, 0)
_nq_lock = threading.Lock()
_nq_active = None             # last observed quiet state (transitions)
_nq_geo_attempted = set()     # ZIPs already looked up this process
_nq_fallback_logged = set()   # fallback reasons already logged


def pvs_night_quiet_enabled():
    return config.get("pvs_night_quiet", True) is not False


def _nq_tz():
    name = str((config.get("backfill") or {}).get("timezone") or "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo


def _sun_times_utc(day, lat, lon):
    """NOAA sunrise/sunset for a local date at lat/lon.

    Returns (sunrise_epoch, sunset_epoch) or None for polar day/night
    or invalid coordinates. Epochs are absolute, so local conversion
    (and DST) is handled by the caller's timezone."""
    try:
        lat = float(lat); lon = float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90 < lat < 90 and -180 <= lon <= 180):
        return None
    doy = day.timetuple().tm_yday
    # Fractional year (radians), evaluated at local noon.
    gamma = 2 * math.pi / 365.0 * (doy - 1 + 0.5)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma)
                       - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma)
                       - 0.040849 * math.sin(2 * gamma))  # minutes
    decl = (0.006918 - 0.399912 * math.cos(gamma)
            + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma)
            + 0.00148 * math.sin(3 * gamma))  # radians
    lat_r = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833))
              / (math.cos(lat_r) * math.cos(decl))
              - math.tan(lat_r) * math.tan(decl))
    if cos_ha < -1 or cos_ha > 1:
        return None  # polar day/night: no sunrise/sunset that date
    ha = math.degrees(math.acos(cos_ha))
    sunrise_min_utc = 720 - 4 * (lon + ha) - eqtime
    sunset_min_utc = 720 - 4 * (lon - ha) - eqtime
    # Anchor on the UTC midnight of the local date's calendar day; the
    # minute offsets may land in the neighbouring UTC day, which the
    # epoch arithmetic handles.
    utc_midnight = cal.timegm((day.year, day.month, day.day, 0, 0, 0, 0, 0, 0))
    return (utc_midnight + sunrise_min_utc * 60,
            utc_midnight + sunset_min_utc * 60)


def _nq_coords():
    """(lat, lon, zip5, place) from the forecast ZIP, or (None,...).

    Order: lat/lon stored in forecast config, geocode disk cache for
    the ZIP, then one zippopotam lookup per ZIP per process."""
    fc = config.get("forecast") or {}
    zip5 = str(fc.get("zip") or "").strip()
    lat, lon = fc.get("lat"), fc.get("lon")
    if lat is not None and lon is not None:
        try:
            return float(lat), float(lon), zip5, ""
        except (TypeError, ValueError):
            pass
    if not (len(zip5) == 5 and zip5.isdigit()):
        return None, None, zip5, ""
    _geo_load_disk()
    hit = _geo_cache.get(zip5)
    if hit and "lat" in hit and "lon" in hit:
        return float(hit["lat"]), float(hit["lon"]), zip5, hit.get("place", "")
    if zip5 in _nq_geo_attempted:
        return None, None, zip5, ""
    _nq_geo_attempted.add(zip5)
    try:
        g = _geocode(zip5)
        return float(g["lat"]), float(g["lon"]), zip5, g.get("place", "")
    except Exception as e:
        log_event("info", f"night quiet: could not geocode forecast ZIP "
                          f"{zip5} ({e}); using fallback window")
        return None, None, zip5, ""


def night_quiet_info(now=None):
    """Current quiet state + tonight's window, computed fresh.

    Keys: enabled, quiet, source ("zip"/"fallback"/"off"), zip, place,
    sunrise_ts/sunset_ts (today, local date), quiet_start_ts and
    resume_ts (the current or next quiet window)."""
    now = time.time() if now is None else now
    tz = _nq_tz()
    local = datetime.fromtimestamp(now, tz)
    info = {"enabled": pvs_night_quiet_enabled(), "quiet": False,
            "source": "off", "zip": "", "place": "",
            "sunrise_ts": None, "sunset_ts": None,
            "quiet_start_ts": None, "resume_ts": None,
            "buffer_minutes": NQ_BUFFER_SECONDS // 60}
    if not info["enabled"]:
        return info
    lat, lon, zip5, place = _nq_coords()
    info["zip"] = zip5
    info["place"] = place
    today = local.date()
    intervals = []  # (quiet_start_epoch, resume_epoch)
    if lat is not None:
        suns = {}
        ok = True
        for delta in (-1, 0, 1, 2):
            d = today + timedelta(days=delta)
            st = _sun_times_utc(d, lat, lon)
            if st is None:
                ok = False
                break
            suns[delta] = st
        if ok:
            info["source"] = "zip"
            info["sunrise_ts"], info["sunset_ts"] = suns[0]
            for delta in (-1, 0, 1):
                intervals.append((suns[delta][1] + NQ_BUFFER_SECONDS,
                                  suns[delta + 1][0] - NQ_BUFFER_SECONDS))
    if not intervals:
        info["source"] = "fallback"
        reason = "no forecast ZIP" if not zip5 else "no coordinates for ZIP"
        if reason not in _nq_fallback_logged:
            _nq_fallback_logged.add(reason)
            log_event("info", f"night quiet: {reason}; using fixed "
                              f"18:00-07:00 local window (add a forecast "
                              f"ZIP in Settings for sunset/sunrise)")
        for delta in (-1, 0, 1):
            d = today + timedelta(days=delta)
            start = datetime(d.year, d.month, d.day, *NQ_FALLBACK_START,
                             tzinfo=tz).timestamp()
            end_d = d + timedelta(days=1)
            end = datetime(end_d.year, end_d.month, end_d.day,
                           *NQ_FALLBACK_END, tzinfo=tz).timestamp()
            intervals.append((start, end))
        # Display-only sunrise/sunset = the fallback window edges today.
        info["sunset_ts"] = intervals[1][0]
        info["sunrise_ts"] = intervals[0][1]
    for start, end in intervals:
        if start <= now < end:
            info["quiet"] = True
            info["quiet_start_ts"], info["resume_ts"] = start, end
            return info
    upcoming = [(s, e) for s, e in intervals if s > now]
    if upcoming:
        info["quiet_start_ts"], info["resume_ts"] = min(upcoming)
    return info


def _nq_clock(ts):
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, _nq_tz()).strftime(
        "%I:%M %p").lstrip("0")


def log_night_quiet_startup():
    info = night_quiet_info()
    if not info["enabled"]:
        log_event("info", "night quiet: off (gateway contacted 24h)")
        return info
    src = (f"ZIP {info['zip']}" + (f" ({info['place']})" if info["place"]
           else "")) if info["source"] == "zip" else "fallback window"
    log_event("info",
              f"night quiet: sunset {_nq_clock(info['sunset_ts'])}, "
              f"sunrise {_nq_clock(info['sunrise_ts'])} ({src}); "
              f"gateway rests {_nq_clock(info['quiet_start_ts'])}-"
              f"{_nq_clock(info['resume_ts'])}"
              + (" (resting now)" if info["quiet"] else ""))
    return info


def night_quiet_active(now=None):
    return night_quiet_info(now)["quiet"]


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

    def enable_telemetry_ws(self):
        """Ask the PVS6 to start its telemetry WebSocket (one HTTPS
        request; the stream itself is then unauthenticated on the LAN)."""
        return self._get_authed("/vars?set=/sys/telemetryws/enable=1")

    def fetch_devices_only(self, force=False):
        """Fetch (at most hourly) and parse just the device list, for
        WebSocket mode where livedata arrives by stream. Returns
        (parsed_devices, stale). A failed fetch keeps the cached list
        and is not retried for an hour, so a sick gateway is not
        hammered by the panel refresh either."""
        now = time.time()
        if (not force and getattr(self, "devices_attempt_at", 0)
                and now - self.devices_attempt_at < PVS_DEVICE_LIST_SECONDS):
            return parse_all({}, self.devices_doc or {}), True
        self.devices_attempt_at = now
        try:
            self.devices_doc = json.loads(
                self._get_authed("/cgi-bin/dl_cgi/devices/list"))
            self.devices_at = time.time()
            return parse_all({}, self.devices_doc), False
        except Exception:
            if self.devices_doc is None:
                raise
            return parse_all({}, self.devices_doc), True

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
    # PVS6 net_p sign: positive = grid SUPPLYING the home (importing),
    # negative = exporting (pypvs LocalAPI: pv_p + net_p + ess_p =
    # site_load_p; user-verified 2026-12-30: 648 W solar + 362 W net
    # = 1.01 kW home). Dashboard convention is the opposite
    # (grid_kw positive = exporting), so flip here at the boundary.
    grid_kw = -net_p
    site_load = fnum(livedata.get("/sys/livedata/site_load_p"))
    return {"pv_kw": pv_p, "grid_kw": grid_kw,
            "grid_dir": "exporting" if grid_kw > 0.005 else ("importing" if grid_kw < -0.005 else "balanced"),
            "home_kw": site_load if site_load is not None else pv_p + net_p,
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
    with _history_lock:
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
    def signed_delta(key):
        # net_en is a signed net-consumption counter: it rises while
        # importing and falls while exporting (pypvs LocalAPI example:
        # net_p +0.675 importing, net_en 6121.310 -> 6121.330).
        # max-min would lose direction and overstate periods that
        # change direction; chronological last-first is the true net
        # (positive = net import over the period).
        vals = [r[key] for r in rs if r.get(key) is not None]
        return round(vals[-1] - vals[0], 3) if len(vals) >= 2 else 0
    imp = exp = 0.0
    for r in rs:
        # Hourly backfill records carry explicit energy for their hour;
        # live records are integrated below. The two never overlap (a
        # backfilled hour had no live records by construction).
        if r.get("backfill"):
            imp += r.get("import_kwh") or 0.0
            exp += r.get("export_kwh") or 0.0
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
    gen = delta("pv_lifetime_kwh")
    if not gen:
        # No lifetime counters in range (pure backfill): sum hourly energy.
        # When counters exist they already include the backfilled period,
        # so summing too would double-count.
        gen = round(sum(r.get("pv_kwh") or 0.0 for r in rs if r.get("backfill")), 3)
    cons = delta("home_lifetime_kwh")
    if not cons:
        cons = round(sum(r.get("home_kwh") or 0.0 for r in rs if r.get("backfill")), 3)
    return {"generated_kwh": gen, "consumed_kwh": cons,
            "net_grid_kwh": signed_delta("net_lifetime_kwh"), "import_kwh": round(imp, 3),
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
    with _history_lock:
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
    # WebSocket fast-reconnect experiment: brief stale/reconnect cycles
    # are expected, so the offline alert has a 10-minute floor in stream
    # mode (a larger user setting still wins) to avoid alert spam.
    offline_minutes = a["gateway_offline_minutes"]
    if pvs_connection_mode() == "websocket":
        offline_minutes = max(offline_minutes, 10)
    quiet = night_quiet_active()
    if not quiet and (not last_ok or time.time() - last_ok > offline_minutes * 60):
        found["gateway_offline"] = ("critical", f"Gateway offline — no successful PVS6 update for over {offline_minutes} min. Last error: {state['last_error'] or 'none yet'}")
    if live:
        mins = now.hour * 60 + now.minute
        if not quiet and a["low_production_enabled"] and hhmm(a["low_production_start"]) <= mins <= hhmm(a["low_production_end"]) and live["pv_kw"] < a["low_production_kw"]:
            found["low_production"] = ("warning", f"Low production: {live['pv_kw']:.2f} kW between {a['low_production_start']}–{a['low_production_end']} (threshold {a['low_production_kw']} kW)")
        expected = int(config.get("expected_panels") or 0)
        if live["panels"]:
            state["panels_seen"] = True
        # Startup race: alert evaluation can run before the first
        # device-list fetch returns, firing "0 of N panels" for ~30 s on
        # every restart. Suppress until panels have been seen once or a
        # 2-minute grace expires (then it is a real problem).
        startup_grace = (not state.get("panels_seen")
                         and time.time() - STARTED < 120)
        if (not quiet and a["missing_inverters_enabled"] and not startup_grace
                and len(live["panels"]) < expected):
            found["missing_inverters"] = ("critical", f"Missing inverters: {len(live['panels'])} of {expected} panels reporting")
        if not quiet and live["pv_kw"] > 0.3 and live.get("pvs_time"):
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
            "enabled": bool((config.get("sense") or {}).get("enabled")),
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
    quiet = night_quiet_active()
    history_live = None
    with lock:
        if state.get("connected") or (not state.get("consecutive_failures")
                                       and not quiet):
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
        if (sense_wanted() or quiet) and sv.get("home_w") is not None:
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
    if not state.get("connected") and (state.get("consecutive_failures")
                                        or night_quiet_active()):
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
_fc_estimate_cache = {"key": None, "ts": 0, "data": None}
_fc_failure = {"key": None, "ts": 0, "retry_after": 0, "error": "", "status": None}
_fc_disk_loaded = False
_fc_lock = threading.Lock()  # coalesces concurrent /api/forecast fetches
_geo_cache = {}
_geo_disk_loaded = False
FC_FRESH_SECONDS = 1800       # serve disk/memory cache without fetching
FC_429_BACKOFF_SECONDS = 900  # Forecast.Solar free tier: wait 15 min
FC_FAIL_BACKOFF_SECONDS = 300


def _atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _fc_load_disk():
    """Load last good forecast + failure backoff once per process, so a
    restart neither refetches a fresh forecast nor retries into a 429."""
    global _fc_disk_loaded
    if _fc_disk_loaded:
        return
    _fc_disk_loaded = True
    try:
        with open(FC_CACHE_PATH) as f:
            d = json.load(f)
    except Exception:
        return
    if not isinstance(d, dict):
        return
    if isinstance(d.get("data"), dict) and d.get("key"):
        _fc_cache.update({"key": d["key"], "ts": d.get("ts") or 0,
                          "data": d["data"]})
    if isinstance(d.get("failure"), dict) and d["failure"].get("key"):
        _fc_failure.update(d["failure"])


def _fc_save_disk():
    try:
        _atomic_write_json(FC_CACHE_PATH, {
            "key": _fc_cache["key"], "ts": _fc_cache["ts"],
            "data": _fc_cache["data"], "failure": dict(_fc_failure)})
    except Exception:
        pass


def _geo_load_disk():
    global _geo_disk_loaded
    if _geo_disk_loaded:
        return
    _geo_disk_loaded = True
    try:
        with open(GEO_CACHE_PATH) as f:
            d = json.load(f)
        if isinstance(d, dict):
            _geo_cache.update({k: v for k, v in d.items()
                               if isinstance(v, dict) and "lat" in v})
    except Exception:
        pass


def _retry_after_seconds(e, now):
    headers = getattr(e, "headers", None) or getattr(e, "hdrs", None)
    raw = None
    if headers is not None:
        try:
            raw = headers.get("Retry-After")
        except Exception:
            raw = None
    if raw is None:
        return None
    raw = str(raw).strip()
    try:
        secs = float(raw)
    except Exception:
        try:
            from email.utils import parsedate_to_datetime
            when = parsedate_to_datetime(raw)
            if when.tzinfo is None:
                from datetime import timezone
                when = when.replace(tzinfo=timezone.utc)
            secs = when.timestamp() - now
        except Exception:
            return None
    if secs <= 0:
        return None
    return min(secs, 7200)  # respect the server, but never wedge for hours


def _fc_record_failure(key, e, now):
    status = getattr(e, "code", None) or getattr(e, "status", None)
    if status is None and "429" in str(e):
        status = 429
    delay = _retry_after_seconds(e, now)
    if delay is None:
        delay = (FC_429_BACKOFF_SECONDS if status == 429
                 else FC_FAIL_BACKOFF_SECONDS)
    _fc_failure.update({"key": key, "ts": now, "retry_after": now + delay,
                        "error": str(e)[:160], "status": status})
    _fc_save_disk()
    return dict(_fc_failure)


def _fc_failure_active(key, now):
    if (_fc_failure.get("key") == key
            and (_fc_failure.get("retry_after") or 0) > now):
        return dict(_fc_failure)
    return None


def _fc_clock(ts):
    return datetime.fromtimestamp(ts).strftime("%I:%M %p").lstrip("0")


def _fc_annotate(data, now, stale=False, failure=None):
    """Copy a cached/estimate payload for serving: source, age, stale and
    retry fields, with expected-now recomputed for the current time."""
    out = json.loads(json.dumps(data))
    fetched = out.get("fetched") or now
    out.setdefault("source", "forecast_solar")
    out["source_label"] = ("estimate (Open-Meteo)"
                           if out["source"] == "open_meteo_estimate"
                           else "Forecast.Solar")
    out["stale"] = bool(stale)
    out["age_seconds"] = max(0, int(now - fetched))
    out["last_updated"] = fetched
    if failure:
        out["retry_after"] = failure.get("retry_after")
        out["next_retry_ts"] = failure.get("retry_after")
        out["refresh_error"] = failure.get("error") or ""
    if out["source"] == "forecast_solar":
        today_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        for dday in out.get("days") or []:
            if dday.get("date") != today_str or not dday.get("points"):
                continue
            pts = sorted(dday["points"], key=lambda x: x["ts"])
            expected = None
            for a, b in zip(pts, pts[1:]):
                if a["ts"] <= now <= b["ts"] and b["ts"] > a["ts"]:
                    expected = round(a["w"] + (b["w"] - a["w"])
                                     * (now - a["ts"]) / (b["ts"] - a["ts"]))
                    break
            if expected is None:
                expected = pts[-1]["w"] if now > pts[-1]["ts"] else pts[0]["w"]
            out["expected_now_w"] = expected
            if all(p.get("wh") is not None for p in pts):
                elapsed = sum(p["wh"] for p in pts if p["ts"] <= now) / 1000.0
                out["remaining_today_kwh"] = round(
                    max(0.0, (dday.get("total_kwh") or 0) - elapsed), 2)
    return out


def _fc_usable(data, now):
    """A cached forecast is usable while it still covers today or later."""
    if not data or not data.get("ok"):
        return False
    today_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    return any((d.get("date") or "") >= today_str
               for d in data.get("days") or [])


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
    _geo_load_disk()
    if zip5 in _geo_cache:
        return _geo_cache[zip5]
    d = _http_json(f"https://api.zippopotam.us/us/{zip5}")
    p = (d.get("places") or [{}])[0]
    out = {"lat": float(p["latitude"]), "lon": float(p["longitude"]),
           "place": p.get("place name", ""), "state": p.get("state abbreviation", "")}
    _geo_cache[zip5] = out
    try:
        _atomic_write_json(GEO_CACHE_PATH, _geo_cache)
    except Exception:
        pass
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
        out.setdefault(t[:10], 0.0)
        if v:
            out[t[:10]] += v / 1000.0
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


def _actual_production_for_day(records, day, now_dt):
    """Production actual for one local calendar day, with coverage state.

    Returns (actual_kwh_or_None, status, source), where status is
    "complete", "partial", or "missing".  A consumption-only backfill
    record is not production evidence: its pv_kwh is null, so a day the
    dashboard was off stays missing instead of rendering as a real zero.
    SunStrong hourly backfill (pv_kwh) is production evidence and is
    picked up automatically once it lands.

    Energy accounting avoids double-counting: backfilled hours add their
    explicit pv_kwh; live records add lifetime-counter deltas only over
    short (<=2 h) consecutive segments, so a counter jump across an
    unrecorded gap is not silently allocated to this day (and cannot
    double-count backfilled hours inside that gap).  Live records with
    pv_kw but no lifetime counter (e.g. Sense solar fallback) integrate
    over short segments instead.
    """
    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    lo, hi = day_start.timestamp(), day_end.timestamp()
    prod = []
    for r in records:
        ts = r.get("ts")
        if ts is None or not (lo <= ts < hi):
            continue
        if r.get("backfill"):
            if r.get("pv_kwh") is not None:
                prod.append(r)
        elif r.get("pv_lifetime_kwh") is not None or r.get("pv_kw") is not None:
            prod.append(r)
    if not prod:
        return None, "missing", "none"
    prod.sort(key=lambda r: r["ts"])

    energy = 0.0
    sources = set()
    # Coverage intervals [start, end] of production evidence, for the
    # complete/partial call.  A backfilled hour covers its hour; a live
    # record covers until the next live record when that is <=2 h away.
    cover = []
    for r in prod:
        if r.get("backfill"):
            energy += r.get("pv_kwh") or 0.0
            sources.add("sense_backfill"
                        if r.get("pv_source") == "sense_cloud"
                        else "backfill")
            cover.append((r["ts"], r["ts"] + 3600))
    live = [r for r in prod if not r.get("backfill")]
    if live:
        sources.add("live")
    for a, b in zip(live, live[1:]):
        dt = b["ts"] - a["ts"]
        if dt <= 0 or dt > 7200:
            cover.append((a["ts"], a["ts"]))
            continue
        cover.append((a["ts"], b["ts"]))
        if a.get("pv_lifetime_kwh") is not None and b.get("pv_lifetime_kwh") is not None:
            energy += max(0.0, b["pv_lifetime_kwh"] - a["pv_lifetime_kwh"])
        elif a.get("pv_kw") is not None and b.get("pv_kw") is not None:
            energy += max(0.0, (a["pv_kw"] + b["pv_kw"]) / 2.0) * dt / 3600.0
    if live:
        cover.append((live[-1]["ts"], live[-1]["ts"]))

    if day >= now_dt.date():
        status = "partial"  # today (or future): actual is so-far only
    else:
        # Complete only when production evidence spans essentially the
        # whole day with no gap over 2 h.  Anything less (dashboard
        # started/stopped mid-day, long outage) is partial, however
        # plausible the summed value looks.
        cover.sort()
        merged = []
        for a, b in cover:
            if merged and a <= merged[-1][1] + 7200:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        complete = (len(merged) == 1 and merged[0][0] <= lo + 1800
                    and merged[0][1] >= hi - 1800)
        status = "complete" if complete else "partial"
    source = ("mixed" if len(sources) > 1 else
              next(iter(sources)) if sources else "none")
    return round(energy, 3), status, source


def forecast_vs_actual(days=10):
    """Last `days` days of forecast vs actual production.

    Forecasts come from the snapshots recorded by record_forecasts
    (nothing is backfilled or invented).  Each row states plainly what
    is missing and why: forecast_status/forecast_missing_reason
    ("predates_tracking" only when the date is before the first
    recorded forecast capture, otherwise "not_recorded" — e.g. the
    dashboard was off) and actual_status ("complete" / "partial" /
    "missing"; missing actuals are null, never zero).
    """
    hist = _fc_hist_load()
    now_dt = datetime.now()
    today = now_dt.date()
    start = today - timedelta(days=days - 1)
    recs = read_history()
    captures = [e[k] for e in hist.values() if isinstance(e, dict)
                for k in ("ahead_on", "same_on") if e.get(k)]
    tracking_since = min(captures) if captures else (
        min(hist.keys()) if hist else None)
    rows = []
    for i in range(days):
        day = start + timedelta(days=i)
        ds = day.isoformat()
        e = hist.get(ds) or {}
        fc = e.get("ahead")
        kind = "day-ahead" if fc is not None else None
        if fc is None:
            fc = e.get("same")
            kind = "same-day" if fc is not None else None
        if fc is not None:
            fc_status, fc_reason = "recorded", None
        elif tracking_since and ds < tracking_since:
            fc_status, fc_reason = "missing", "predates_tracking"
        else:
            fc_status, fc_reason = "missing", "not_recorded"
        actual, actual_status, actual_source = _actual_production_for_day(
            recs, day, now_dt)
        rows.append({"date": ds, "forecast_kwh": fc, "forecast_kind": kind,
                     "forecast_status": fc_status,
                     "forecast_missing_reason": fc_reason,
                     "actual_kwh": actual, "actual_status": actual_status,
                     "actual_source": actual_source,
                     "today": ds == today.isoformat()})
    return {"rows": rows, "tracking_since": tracking_since}


def _build_week_month(om, fs_by_date, kwp, today_str):
    """Week/month bars: Forecast.Solar days where available, otherwise
    Open-Meteo radiation x system size x performance ratio. With an
    empty fs_by_date every future day is an Open-Meteo estimate."""
    factor = kwp * 0.85
    base = datetime.now().date()
    week = []
    for i in range(7):
        ds = (base + timedelta(days=i)).strftime("%Y-%m-%d")
        if ds in fs_by_date:
            week.append({"date": ds, "kwh": fs_by_date[ds], "source": "solar"})
        elif ds in om:
            week.append({"date": ds, "kwh": round(om[ds] * factor, 2),
                         "source": "estimate"})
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
            elif ds2 in om:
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
        elif ds in om:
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
    return week, month


def _om_estimate_forecast(key, zip5, tilt, az_compass, kwp, geo, now, failure):
    """Daily estimate from Open-Meteo radiation when Forecast.Solar is
    unavailable and no usable cache exists. Deliberately NOT passed to
    record_forecasts: estimates must not pollute forecast grading."""
    om = _om_daily(geo["lat"], geo["lon"])
    factor = kwp * 0.85
    today_str = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    dates = [d for d in sorted(om) if d >= today_str][:2]
    if not dates:
        raise ValueError("Open-Meteo returned no upcoming days")
    out_days = [{"date": ds, "total_kwh": round(om[ds] * factor, 2),
                 "peak_w": None, "peak_ts": None, "points": [],
                 "source": "estimate"} for ds in dates]
    try:
        week, month = _build_week_month(om, {}, kwp, today_str)
    except Exception:
        week, month = None, None
    data = {"ok": True, "zip": zip5, "place": geo.get("place", ""),
            "state": geo.get("state", ""), "lat": geo["lat"], "lon": geo["lon"],
            "tilt": tilt, "azimuth": az_compass, "kwp": kwp, "fetched": now,
            "days": out_days, "expected_now_w": None,
            "remaining_today_kwh": None, "week": week, "month": month,
            "source": "open_meteo_estimate", "estimate": True}
    _fc_estimate_cache.update({"key": key, "ts": now, "data": data})
    return _fc_annotate(data, now, stale=False, failure=failure)


def _fc_fallback(key, zip5, tilt, az_compass, kwp, geo_hint, now, failure,
                 allow_geocode=True):
    """Serve stale cache, else a cached/fresh Open-Meteo estimate, else a
    plain error. Never hits Forecast.Solar (caller owns backoff)."""
    if _fc_cache["key"] == key and _fc_usable(_fc_cache["data"], now):
        return _fc_annotate(_fc_cache["data"], now, stale=True,
                            failure=failure)
    if (_fc_estimate_cache["key"] == key and _fc_estimate_cache["data"]
            and now - _fc_estimate_cache["ts"] < FC_FRESH_SECONDS
            and _fc_usable(_fc_estimate_cache["data"], now)):
        return _fc_annotate(_fc_estimate_cache["data"], now, stale=False,
                            failure=failure)
    geo = geo_hint
    if geo is None:
        _geo_load_disk()
        geo = _geo_cache.get(zip5)
    err = (failure or {}).get("error") or "Forecast.Solar unavailable"
    try:
        if geo is None:
            if not allow_geocode:
                raise ValueError(err)
            geo = _geocode(zip5)
        return _om_estimate_forecast(key, zip5, tilt, az_compass, kwp,
                                     geo, now, failure)
    except Exception as e:
        retry = (failure or {}).get("retry_after")
        msg = f"Forecast unavailable right now: {err[:120]}"
        if retry:
            msg += f" Retrying after {_fc_clock(retry)}."
        return {"ok": False, "error": "fetch_failed", "message": msg,
                "retry_after": retry, "next_retry_ts": retry,
                "source": None, "source_label": None}


def get_forecast():
    """Expected production from Forecast.Solar (free, no key) for the ZIP in
    Settings. Last good result persists in forecast_cache.json: served
    fresh for 30 min across restarts, stale (labelled, with age) when a
    refresh fails. Failures back off (Retry-After, else 15 min on 429 /
    5 min otherwise, persisted) instead of retrying on every page load;
    with no usable cache an Open-Meteo daily estimate is served, clearly
    labelled and never recorded for forecast-vs-actual grading."""
    fc = config.get("forecast") or {}
    zip5 = str(fc.get("zip") or "").strip()
    if not (len(zip5) == 5 and zip5.isdigit()):
        return {"ok": False, "error": "no_zip",
                "message": "Add your ZIP code in Settings → Solar forecast card to turn on the forecast."}
    kwp = system_specs()["capacity_kw"]
    if kwp <= 0:
        return {"ok": False, "error": "no_capacity",
                "message": "Set your system size in Settings → PVS6 gateway card (system size in kW, or panel watts + expected panels) to turn on the forecast."}
    try:
        tilt = float(fc.get("tilt") or 35)
    except Exception:
        tilt = 35.0
    try:
        az_compass = float(fc.get("azimuth") or 180)
    except Exception:
        az_compass = 180.0
    key = f"{zip5}|{tilt}|{az_compass}|{kwp}"
    with _fc_lock:  # concurrent page loads coalesce into one fetch
        _fc_load_disk()
        now = time.time()
        if (_fc_cache["key"] == key and _fc_cache["data"]
                and now - _fc_cache["ts"] < FC_FRESH_SECONDS
                and _fc_usable(_fc_cache["data"], now)):
            return _fc_annotate(_fc_cache["data"], now, stale=False)
        geo_hint = None
        if _fc_cache["data"] and _fc_cache["data"].get("zip") == zip5:
            d0 = _fc_cache["data"]
            if d0.get("lat") is not None and d0.get("lon") is not None:
                geo_hint = {"lat": d0["lat"], "lon": d0["lon"],
                            "place": d0.get("place", ""),
                            "state": d0.get("state", "")}
        failure = _fc_failure_active(key, now)
        if failure:
            return _fc_fallback(key, zip5, tilt, az_compass, kwp,
                                geo_hint, now, failure)
        try:
            g = _geocode(zip5)
        except Exception as e:
            failure = _fc_record_failure(key, e, now)
            return _fc_fallback(key, zip5, tilt, az_compass, kwp,
                                geo_hint, now, failure, allow_geocode=False)
        try:
            az_api = az_compass - 180.0  # Forecast.Solar azimuth: 0 = south, -90 = east, 90 = west
            url = (f"https://api.forecast.solar/estimate/{g['lat']}/{g['lon']}"
                   f"/{tilt:g}/{az_api:g}/{kwp:g}")
            d = _http_json(url)
            res = d.get("result") or {}
            watts = res.get("watts") or {}
            wh_period = res.get("watt_hours_period") or {}
            wh_day = res.get("watt_hours_day") or {}
            if not wh_day:
                raise ValueError("Forecast.Solar returned no daily totals")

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
            # Days Forecast.Solar totals but gives no hourly points for
            # still belong in the payload (today/tomorrow strip).
            for date in sorted(wh_day):
                if date not in by_day:
                    out_days.append({"date": date,
                                     "total_kwh": round((wh_day.get(date) or 0) / 1000.0, 2),
                                     "peak_w": None, "peak_ts": None,
                                     "points": []})
            out_days.sort(key=lambda x: x["date"])
            today_str = datetime.now().strftime("%Y-%m-%d")
            record_forecasts(out_days)
            # week + month beyond Forecast.Solar's horizon: Open-Meteo
            # radiation estimate (see _build_week_month).
            week = None
            month = None
            try:
                om = _om_daily(g["lat"], g["lon"])
                fs_by_date = {d["date"]: d["total_kwh"] for d in out_days}
                week, month = _build_week_month(om, fs_by_date, kwp, today_str)
            except Exception:
                week = None
                month = None
            data = {"ok": True, "zip": zip5, "place": g["place"], "state": g["state"],
                    "lat": g["lat"], "lon": g["lon"], "tilt": tilt, "azimuth": az_compass,
                    "kwp": kwp, "fetched": now, "days": out_days,
                    "expected_now_w": None, "remaining_today_kwh": None,
                    "week": week, "month": month,
                    "source": "forecast_solar", "estimate": False}
            _fc_cache.update({"key": key, "ts": now, "data": data})
            _fc_failure.update({"key": None, "ts": 0, "retry_after": 0,
                                "error": "", "status": None})
            _fc_save_disk()
            return _fc_annotate(data, now, stale=False)
        except Exception as e:
            failure = _fc_record_failure(key, e, now)
            return _fc_fallback(key, zip5, tilt, az_compass, kwp,
                                g, now, failure)

# ---------------- PVS6 WebSocket live stream (v2.9.5 candidate) ----------------
# Alternative to gentle polling: after one authenticated HTTPS request
# that switches the gateway's telemetry stream on, the PVS6 pushes
# livedata JSON about once a second over a persistent WebSocket
# (ws://<host>:9002, no auth on the stream itself). No repeated
# livedata requests, logins, or TLS handshakes. The device list is
# still fetched at most hourly for panels/lifetime/supervisor.
# v2.9.23 bounded fast-reconnect experiment: live evidence showed the
# stream going stale ~5.5-7 minutes after connect despite 30s pings,
# and a manual restart recovering immediately. So a stream that was
# healthy (received power messages) and then goes stale/drops now
# reconnects after 60s, capped at 12 fast reconnects per rolling
# hour. If enable/connect itself fails — gateway truly down — the
# old 15/30/60-minute backoff still applies: leave it alone.
# Stdlib only: the Sense stream's websocket-client package is optional
# on the Mac, so this client speaks RFC 6455 over a raw socket.

PVS_WS_STALE_SECONDS = 45
PVS_WS_FAST_RECONNECT_SECONDS = 60
PVS_WS_FAST_RECONNECT_CAP = 12        # per rolling hour, then 15-min retry
PVS_WS_FAST_RECONNECT_WINDOW = 3600
PVS_WS_HEALTHY_RESET_SECONDS = 1800   # >30 min healthy resets counters
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ws_gen = 0
_ws_client = None
_ws_last_broadcast = 0.0


def pvs_connection_mode():
    return ("websocket" if str(config.get("pvs_connection_mode") or "").lower()
            == "websocket" else "poll")


class PVSWebSocketError(Exception):
    pass


class PVSWebSocketClient:
    """Minimal RFC 6455 client for the PVS6 telemetry stream.

    Calls on_params(dict) for each {"notification": "power", ...}
    message, on_failure(error, delay_seconds, next_retry_ts) after
    each failed attempt or dropped connection, and
    on_state(state) with "connecting"/"connected", and
    on_cycle(info) once per ended cycle with connected duration,
    frame count, stale gap, delay and reconnect attempt count.
    run() blocks until stop() is called. A cycle that received
    power messages then went stale/dropped reconnects fast (60s,
    capped); a cycle that never got a message (enable/connect
    failure) uses the gentle 15/30/60 backoff ladder."""

    def __init__(self, host, port=9002, on_params=None, on_failure=None,
                 on_state=None, enable_callback=None, on_cycle=None,
                 backoff=PVS_FAILURE_BACKOFF,
                 stale_seconds=PVS_WS_STALE_SECONDS, connect_timeout=10,
                 fast_reconnect_seconds=PVS_WS_FAST_RECONNECT_SECONDS,
                 fast_reconnect_cap=PVS_WS_FAST_RECONNECT_CAP,
                 fast_reconnect_window=PVS_WS_FAST_RECONNECT_WINDOW,
                 healthy_reset_seconds=PVS_WS_HEALTHY_RESET_SECONDS):
        self.host, self.port = host, int(port)
        self.on_params = on_params or (lambda params: None)
        self.on_failure = on_failure or (lambda e, d, nxt: None)
        self.on_state = on_state or (lambda s: None)
        self.enable_callback = enable_callback
        self.on_cycle = on_cycle or (lambda info: None)
        self.backoff = tuple(backoff) or PVS_FAILURE_BACKOFF
        self.stale_seconds = stale_seconds
        self.connect_timeout = connect_timeout
        self.fast_reconnect_seconds = fast_reconnect_seconds
        self.fast_reconnect_cap = fast_reconnect_cap
        self.fast_reconnect_window = fast_reconnect_window
        self.healthy_reset_seconds = healthy_reset_seconds
        self._fast_reconnects = []   # monotonic stamps, rolling window
        self._last_power_at = None   # monotonic, across cycles
        self._cycle_frames = 0
        self._cycle_connected_at = None
        self._stop = threading.Event()
        self._sock = None
        self._send_lock = threading.Lock()

    def stop(self):
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    @property
    def stopped(self):
        return self._stop.is_set()

    def run(self):
        failures = 0
        while not self._stop.is_set():
            got_message = False
            cycle_start = time.monotonic()
            self._cycle_frames = 0
            self._cycle_connected_at = None
            try:
                self.on_state("connecting")
                if self.enable_callback is not None:
                    self.enable_callback()
                got_message = self._connect_once()
                if self._stop.is_set():
                    break
                raise PVSWebSocketError("stream closed by gateway")
            except Exception as e:
                if self._stop.is_set():
                    break
                # Stale/drop raises out of _connect_once, so its return
                # value never lands; frames received is the truth.
                got_message = got_message or self._cycle_frames > 0
                now = time.monotonic()
                connected_for = (now - self._cycle_connected_at
                                 if self._cycle_connected_at else 0.0)
                # A long healthy stream resets both counters.
                if connected_for > self.healthy_reset_seconds:
                    self._fast_reconnects = []
                    failures = 0
                self._fast_reconnects = [
                    t for t in self._fast_reconnects
                    if now - t < self.fast_reconnect_window]
                cap_hit = False
                if got_message and len(self._fast_reconnects) < self.fast_reconnect_cap:
                    # Healthy stream went stale/dropped: bounded fast
                    # reconnect (the experiment).
                    delay = self.fast_reconnect_seconds
                    self._fast_reconnects.append(now)
                    failures = 0
                    mode = "fast"
                elif got_message:
                    # Cap reached: fall back to the 15-minute retry.
                    delay = self.backoff[0]
                    cap_hit = True
                    mode = "cap"
                else:
                    # Enable/connect itself failed (or no message ever
                    # arrived): gateway truly down, gentle backoff.
                    delay = self.backoff[min(failures, len(self.backoff) - 1)]
                    failures += 1
                    mode = "backoff"
                since_power = (now - self._last_power_at
                               if self._last_power_at else now - cycle_start)
                info = {
                    "error": str(e),
                    "connected_seconds": round(connected_for, 1),
                    "frames": self._cycle_frames,
                    "stale_gap_seconds": round(since_power + delay, 1),
                    "delay_seconds": delay,
                    "mode": mode,
                    "cap_hit": cap_hit,
                    "fast_reconnects_last_hour": len(self._fast_reconnects),
                    "reconnect_attempt": len(self._fast_reconnects),
                }
                try:
                    self.on_cycle(info)
                except Exception:
                    pass
                try:
                    self.on_failure(e, delay, time.time() + delay)
                except Exception:
                    pass
                self._stop.wait(delay)

    # -- wire protocol --

    def _connect_once(self):
        """Connect, handshake, and read frames until close/error/stale.
        Returns True if at least one power message arrived."""
        sock = socket.create_connection((self.host, self.port),
                                        timeout=self.connect_timeout)
        self._sock = sock
        got_message = False
        try:
            buf = self._handshake(sock)
            self._cycle_connected_at = time.monotonic()
            self.on_state("connected")
            last_frame = time.monotonic()
            last_power = last_frame
            last_ping = last_frame
            frag_opcode, frag_payload = None, bytearray()
            while not self._stop.is_set():
                frame, buf = self._read_frame(sock, buf, last_power)
                if frame is None:  # recv timed out; ping + re-check stale
                    now = time.monotonic()
                    if now - last_power > self.stale_seconds:
                        raise PVSWebSocketError(
                            f"stream stale (no power message for "
                            f"{self.stale_seconds:g}s)")
                    if now - last_ping >= 30:
                        # Reference client (pypvs/aiohttp) heartbeats
                        # every 30s; without client pings the PVS6
                        # stopped pushing after ~2 minutes live.
                        self._send_frame(sock, 0x9, b"hb")
                        last_ping = now
                    continue
                last_frame = time.monotonic()
                fin, opcode, payload = frame
                if opcode == 0x9:      # ping -> pong, same payload
                    self._send_frame(sock, 0xA, payload)
                    continue
                if opcode == 0xA:      # pong
                    continue
                if opcode == 0x8:      # close
                    try:
                        self._send_frame(sock, 0x8, payload[:2])
                    except OSError:
                        pass
                    return got_message
                if opcode in (0x1, 0x2):   # text / binary start
                    frag_opcode, frag_payload = opcode, bytearray(payload)
                elif opcode == 0x0:        # continuation
                    if frag_opcode is None:
                        raise PVSWebSocketError("continuation without start")
                    frag_payload += payload
                else:
                    raise PVSWebSocketError(f"unknown opcode {opcode}")
                if not fin:
                    continue
                message, frag_opcode = bytes(frag_payload), None
                frag_payload = bytearray()
                if message and opcode in (0x1, 0x0):
                    try:
                        data = json.loads(message.decode("utf-8", "replace"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if (isinstance(data, dict)
                            and data.get("notification") == "power"
                            and isinstance(data.get("params"), dict)):
                        got_message = True
                        last_power = time.monotonic()
                        self._last_power_at = last_power
                        self._cycle_frames += 1
                        self.on_params(data["params"])
            return got_message
        finally:
            if self._sock is sock:
                self._sock = None
            try:
                sock.close()
            except OSError:
                pass

    def _handshake(self, sock):
        key = base64.b64encode(os.urandom(16)).decode()
        host_hdr = self.host if self.port == 80 else f"{self.host}:{self.port}"
        req = (f"GET / HTTP/1.1\r\nHost: {host_hdr}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
               "\r\n")
        sock.sendall(req.encode())
        sock.settimeout(self.connect_timeout)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise PVSWebSocketError("gateway closed during handshake")
            buf += chunk
            if len(buf) > 65536:
                raise PVSWebSocketError("handshake response too large")
        head, buf = buf.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101" not in lines[0]:
            raise PVSWebSocketError(f"handshake refused: {lines[0][:120]}")
        accept = ""
        for line in lines[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                accept = line.split(":", 1)[1].strip()
        expected = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        if accept and accept != expected:
            raise PVSWebSocketError("handshake accept key mismatch")
        return buf

    def _read_frame(self, sock, buf, last_frame):
        """Return ((fin, opcode, payload), rest) or (None, buf) on a
        recv timeout so the caller can check staleness/stop. Handles
        frames split across TCP packets and coalesced frames."""
        while True:
            parsed = self._try_parse_frame(buf)
            if parsed is not None:
                return parsed
            remaining = self.stale_seconds - (time.monotonic() - last_frame)
            sock.settimeout(max(0.05, min(5.0, remaining)))
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, TimeoutError):
                return None, buf
            if not chunk:
                raise PVSWebSocketError("connection closed by gateway")
            buf += chunk

    @staticmethod
    def _try_parse_frame(buf):
        if len(buf) < 2:
            return None
        fin = bool(buf[0] & 0x80)
        opcode = buf[0] & 0x0F
        masked = bool(buf[1] & 0x80)
        length = buf[1] & 0x7F
        pos = 2
        if length == 126:
            if len(buf) < pos + 2:
                return None
            length = int.from_bytes(buf[pos:pos + 2], "big")
            pos += 2
        elif length == 127:
            if len(buf) < pos + 8:
                return None
            length = int.from_bytes(buf[pos:pos + 8], "big")
            pos += 8
        mask = b""
        if masked:
            if len(buf) < pos + 4:
                return None
            mask = buf[pos:pos + 4]
            pos += 4
        if len(buf) < pos + length:
            return None
        payload = bytearray(buf[pos:pos + length])
        if masked:
            for i in range(len(payload)):
                payload[i] ^= mask[i % 4]
        return (fin, opcode, bytes(payload)), buf[pos + length:]

    def _send_frame(self, sock, opcode, payload=b""):
        # Client frames must be masked (RFC 6455 section 5.3).
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += length.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += length.to_bytes(8, "big")
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            sock.sendall(bytes(header) + mask + masked)


def _ws_time(v):
    """Stream timestamps may be seconds or milliseconds."""
    t = fnum(v)
    if t is None:
        return None
    if t > time.time() + 365 * 86400:
        t = t / 1000.0
    return t


def apply_ws_params(params):
    """Merge one telemetry-stream message into the live state.

    Sign convention identical to /vars livedata: net_p positive =
    grid supplying (importing), so home = pv + net and dashboard
    grid_kw (positive = exporting) = -net_p. User-verified
    2026-12-30 (648 W solar + 362 W net = 1.01 kW home, grid in).
    Consumption source follows Settings
    exactly as in poll mode. History is written at most every
    15 minutes and browsers are pushed at most once a second, so a
    1-second stream does not become 1-second disk/SSE traffic."""
    global _ws_last_broadcast
    now = time.time()
    pv_kw = fnum(params.get("pv_p"), 0.0) or 0.0
    # net_p positive = importing; dashboard grid_kw positive = exporting.
    net_kw = -(fnum(params.get("net_p"), 0.0) or 0.0)
    site_load = fnum(params.get("site_load_p"))
    sv = sense_fetch()
    with lock:
        live = dict(state.get("live") or {})
    live.setdefault("panels", [])
    live.setdefault("supervisor", {})
    live.setdefault("meters", {})
    live["pv_kw"] = pv_kw
    live["pv_source"] = "pvs_ws"
    live["solar_fallback"] = False
    live["pv_lifetime_kwh"] = fnum(params.get("pv_en"),
                                   live.get("pv_lifetime_kwh"))
    live["net_lifetime_kwh"] = fnum(params.get("net_en"),
                                    live.get("net_lifetime_kwh"))
    live["home_lifetime_kwh"] = fnum(params.get("site_load_en"),
                                     live.get("home_lifetime_kwh"))
    live["pvs_time"] = _ws_time(params.get("time")) or live.get("pvs_time")
    fetched = live.get("devices_fetched_at")
    live["devices_stale"] = not fetched or now - fetched >= PVS_DEVICE_LIST_SECONDS
    live["sense"] = sv
    pvs_home = site_load if site_load is not None else pv_kw - net_kw
    if sense_wanted() and sv.get("ok") and sv.get("home_w") is not None:
        live["pvs_home_kw"] = pvs_home
        live["pvs_grid_kw"] = net_kw
        live["home_kw"] = round(sv["home_w"] / 1000.0, 3)
        live["grid_kw"] = round(pv_kw - live["home_kw"], 3)
        live["home_source"] = "sense"
    else:
        live["home_kw"] = pvs_home
        live["grid_kw"] = net_kw
        live["home_source"] = "pvs"
        live["pvs_home_kw"] = pvs_home
        live["pvs_grid_kw"] = net_kw
    live["pvs_pv_kw"] = pv_kw
    live["grid_dir"] = _grid_dir(live["grid_kw"])
    history_live = None
    with lock:
        state["live"] = live
        state["connected"] = True
        state["last_poll"] = state["last_success"] = now
        state["last_error"] = ""
        state["consecutive_failures"] = 0
        state["ws_state"] = "live"
        state["ws_last_message"] = now
        state["ws_next_retry"] = None
        state["ws_messages"] = state.get("ws_messages", 0) + 1
        if now - state.get("last_ws_history", 0) >= PVS_MIN_POLL_SECONDS:
            state["last_ws_history"] = now
            history_live = dict(live)
    if history_live is not None:
        try:
            append_history(history_live)
        except OSError:
            pass
        sense_observe(sv)
        evaluate_alerts(live)
    if now - _ws_last_broadcast >= 1.0:
        _ws_last_broadcast = now
        broadcast_status()
    return live


def _ws_on_failure(gen, error, delay, next_retry):
    if gen != _ws_gen or pvs_connection_mode() != "websocket":
        return
    with lock:
        state["connected"] = False
        state["last_error"] = str(error)[:300]
        state["last_poll"] = time.time()
        state["poll_failures"] += 1
        state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
        state["ws_state"] = "backoff"
        state["ws_next_retry"] = next_retry
        state["next_poll_after"] = next_retry
    log_event("error", f"PVS6 websocket failed: {error} "
                       f"(retry in {int(delay)}s)")
    sv = sense_fetch()
    sense_observe(sv)
    _apply_sense_solar_fallback(sv)
    evaluate_alerts(None)
    broadcast_status()


def _ws_on_cycle(gen, info):
    """One info line per stream cycle so the experiment is quantifiable
    from collector.log: how long it stayed connected, how many power
    frames arrived, the expected stale gap until the next attempt,
    and which reconnect path was taken."""
    if gen != _ws_gen or pvs_connection_mode() != "websocket":
        return
    note = ""
    if info.get("cap_hit"):
        note = (f" — fast-reconnect cap reached "
                f"({PVS_WS_FAST_RECONNECT_CAP}/hour), using 15-min retry")
    log_event("info",
              f"PVS6 websocket cycle: connected "
              f"{info['connected_seconds']:.0f}s, {info['frames']} frames, "
              f"stale gap ~{info['stale_gap_seconds']:.0f}s, "
              f"reconnect attempt {info['reconnect_attempt']} "
              f"({info['mode']}, retry in {int(info['delay_seconds'])}s)"
              f"{note} — {info['error']}")


def restart_pvs_collectors():
    """Settings changed host/serial/mode: stop the stream client (the
    collector thread restarts it with the new settings) and clear
    failure cooldowns so the new configuration is tried promptly."""
    global _ws_gen
    _ws_gen += 1
    if _ws_client is not None:
        _ws_client.stop()
    with lock:
        state["consecutive_failures"] = 0
        state["next_poll_after"] = 0
        state["ws_next_retry"] = None


def night_quiet_tick():
    """Observe quiet transitions (called by collector loops).

    Entering quiet: stop the stream client, mark resting, clear the
    gateway-offline alert path, hand live values to Sense. Resuming:
    clear cooldowns so polling/stream reconnect immediately and run
    the morning backfill. Returns the current info dict."""
    global _nq_active
    info = night_quiet_info()
    quiet = info["quiet"]
    with _nq_lock:
        prev = _nq_active
        _nq_active = quiet
    if prev is None:
        if quiet:
            with lock:
                state["connected"] = False
                state["ws_state"] = "resting"
            if _ws_client is not None:
                _ws_client.stop()
        return info
    if quiet and not prev:
        log_event("info", f"night quiet: gateway resting until sunrise "
                          f"({_nq_clock(info['resume_ts'])}); Sense stays live")
        if _ws_client is not None:
            _ws_client.stop()
        with lock:
            state["connected"] = False
            state["ws_state"] = "resting"
            state["ws_next_retry"] = info["resume_ts"]
        sv = sense_fetch()
        sense_observe(sv)
        _apply_sense_solar_fallback(sv)
        evaluate_alerts(state.get("live"))
        broadcast_status()
    elif prev and not quiet:
        log_event("info", "night quiet: sunrise — resuming gateway contact")
        with lock:
            state["next_poll_after"] = 0
            state["ws_next_retry"] = None
            if state.get("ws_state") == "resting":
                state["ws_state"] = "off"
        if (config.get("backfill") or {}).get("enabled"):
            bf_start(manual=False)
        broadcast_status()
    return info


def pvs_ws_collector():
    global _ws_client
    while True:
        info = night_quiet_tick()
        if info["quiet"]:
            with lock:
                state["ws_state"] = "resting"
            time.sleep(10)
            continue
        if pvs_connection_mode() != "websocket" or not configured():
            with lock:
                if state.get("ws_state") != "off":
                    state["ws_state"] = "off"
            time.sleep(2)
            continue
        gen, host, serial = _ws_gen, config["host"], config["serial"]
        try:
            port = int(config.get("pvs_ws_port") or 9002)
        except (TypeError, ValueError):
            port = 9002

        def enable():
            if gen != _ws_gen:
                raise PVSWebSocketError("settings changed")
            get_client().enable_telemetry_ws()

        def on_state(s):
            if gen == _ws_gen:
                with lock:
                    state["ws_state"] = s

        client = PVSWebSocketClient(
            host, port,
            on_params=lambda params: (gen == _ws_gen
                                      and apply_ws_params(params)),
            on_failure=lambda e, d, nxt: _ws_on_failure(gen, e, d, nxt),
            on_state=on_state, enable_callback=enable,
            on_cycle=lambda info: _ws_on_cycle(gen, info))
        _ws_client = client
        log_event("info", "PVS6 websocket mode: enabling telemetry stream")
        try:
            client.run()
        finally:
            if _ws_client is client:
                _ws_client = None


def pvs_ws_watchdog():
    """Hourly device-list refresh plus alert/fallback upkeep while in
    WebSocket mode. Touches the PVS6 only for the hourly device list;
    everything else here is local or Sense-cloud."""
    last_eval = 0.0
    while True:
        time.sleep(30)
        info = night_quiet_tick()
        if info["quiet"]:
            # No device-list fetch while resting; keep Sense live and
            # alerts evaluated (gateway-offline is suppressed).
            sv = sense_fetch()
            sense_observe(sv)
            _apply_sense_solar_fallback(sv)
            now = time.time()
            if now - last_eval >= 60:
                last_eval = now
                evaluate_alerts(state.get("live"))
                broadcast_status()
            continue
        if pvs_connection_mode() != "websocket" or not configured():
            continue
        try:
            parsed, stale = get_client().fetch_devices_only()
            with lock:
                live = dict(state.get("live") or {})
                live["panels"] = parsed["panels"]
                live["supervisor"] = parsed["supervisor"]
                live["meters"] = parsed["meters"]
                live["devices_fetched_at"] = get_client().devices_at or None
                live["devices_stale"] = stale
                if state.get("live") is not None:
                    state["live"] = live
            broadcast_status()
        except Exception as e:
            log_event("error", f"PVS6 device list failed: {e}")
        now = time.time()
        if not state.get("connected") and state.get("consecutive_failures"):
            # Keep Sense solar fallback fresh and let the
            # gateway-offline alert fire on schedule even though no
            # PVS6 messages are arriving to trigger evaluation.
            sv = sense_fetch()
            sense_observe(sv)
            _apply_sense_solar_fallback(sv)
            if now - last_eval >= 60:
                last_eval = now
                evaluate_alerts(None)
                broadcast_status()
        elif now - last_eval >= PVS_MIN_POLL_SECONDS:
            last_eval = now
            evaluate_alerts(state.get("live"))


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
    if night_quiet_active():
        return False  # resting until sunrise; manual test still works
    if pvs_connection_mode() == "websocket":
        return False  # livedata arrives by stream; never poll it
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
            live["pvs_home_kw"] = live["home_kw"]
            live["pvs_grid_kw"] = live["grid_kw"]
        live["pvs_pv_kw"] = live["pv_kw"]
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
        info = night_quiet_tick()
        if info["quiet"]:
            if pvs_connection_mode() != "websocket":
                # Sense keeps home/grid live while the gateway rests.
                sv = sense_fetch()
                sense_observe(sv)
                _apply_sense_solar_fallback(sv)
                evaluate_alerts(state.get("live"))
                broadcast_status()
            time.sleep(30)
            continue
        if pvs_connection_mode() == "websocket":
            time.sleep(10)
            continue
        poll_once()
        # Sleep until the next allowed attempt. An open tab no longer
        # tightens the PVS6 cadence at all; Sense still streams live.
        wait = state.get("next_poll_after", 0) - time.time()
        if wait <= 0:
            wait = effective_poll_seconds()
        time.sleep(max(10, min(wait, 3600)))


def test_connection():
    if pvs_connection_mode() == "websocket" and not night_quiet_active():
        live = state.get("live") or {}
        return {"ok": bool(state.get("connected")), "latency_ms": 0,
                "panels": len(live.get("panels") or []),
                "pv_kw": live.get("pv_kw"),
                "supervisor": live.get("supervisor") or {},
                "error": "" if state.get("connected") else
                (state.get("last_error") or "websocket not connected yet")}
    t0 = time.time()
    wait = state.get("next_poll_after", 0) - time.time()
    if wait > 0 and state.get("consecutive_failures") and not night_quiet_active():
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
            "sense_ok": _sense["ok"], "version": "2.9.25",
            "night_quiet": night_quiet_info(),
            "pvs_connection_mode": pvs_connection_mode(),
            "ws_state": state.get("ws_state", "off"),
            "ws_last_message": state.get("ws_last_message"),
            "ws_next_retry": state.get("ws_next_retry"),
            "ws_messages": state.get("ws_messages", 0)}


# ---------------- history backfill (v2.9.8; login fix v2.9.9; partial v2.9.10) ----------------
# When the dashboard is off, the PVS6 local API cannot replay the missing
# hours. Two clouds can, at hourly resolution:
#  - SunStrong (unofficial app API): per-panel hourly production works on
#    the free tier (~2 years); system production/consumption/grid hourly
#    needs a premium subscription. We try the system endpoint first and
#    fall back to summing panels automatically.
#  - Sense (unofficial, via sense_energy >= 0.15): get_trend_data with
#    Scale.HOUR fetches one past hour's usage/production/grid per call
#    (get_stat keys usage/production/from_grid/to_grid, verified against
#    the sense-energy 0.15 docs). Sense production is PROVISIONAL
#    (v2.9.16): it fills missing pv hours labelled sense_cloud, those
#    hours stay SunStrong-pending, and a later SunStrong value
#    supersedes only sense_cloud pv — never live/PVS/SunStrong values.
# Backfilled hours are written as hourly records labelled with their
# source; live records are never overwritten or duplicated. Credentials
# live only in config.json and are never logged or exported.
# API behavior per sg1888/SunPower-Sunstrong-Data-Downloader (no license
# file in that repo; this is an independent implementation of the same
# documented endpoints, not copied code).

BF_AUTH_URL = "https://edp-api.edp.sunstrongmonitoring.com/v1/auth/okta/signin"
BF_GRAPHQL_URL = "https://edp-api-graphql.mysunstrong.com/graphql"
BF_MIN_GAP_SECONDS = 7200        # only gaps longer than 2h are backfilled
BF_CAP_DAYS = 31                 # most recent 31 days of gaps per run
BF_PACE_SECONDS = 0.4            # gentle spacing between cloud requests
BF_LOGIN_RETRY_SECONDS = 2       # pause before the one 5xx login retry

_bf_state = {"running": False, "last_run": None, "added": 0,
             "error": "", "detail": ""}
_bf_lock = threading.Lock()
_bf_transport = None             # tests inject a fake POST transport
_bf_sense_client = None          # tests inject a fake Sense client


class BackfillError(Exception):
    pass


def _bf_tz(name=""):
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo


def _bf_parse_ts(value, tz, seen_naive=None):
    """Epoch seconds for an API timestamp: epoch s/ms, ISO with offset/Z,
    or naive site-local. Naive repeats within one response (fall-back DST
    hour) get fold=1 on the second occurrence via seen_naive."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e11 else v
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        fold = 0
        if seen_naive is not None:
            if text in seen_naive:
                fold = 1
            seen_naive.add(text)
        dt = dt.replace(tzinfo=tz, fold=fold)
    return dt.timestamp()


def bf_find_gaps(records, now=None, min_gap=BF_MIN_GAP_SECONDS,
                 cap_days=BF_CAP_DAYS):
    """Missing ranges (start_epoch, end_epoch) longer than min_gap,
    including a trailing gap up to the last completed hour. Capped to
    the most recent cap_days."""
    now = now or time.time()
    ts = sorted(r["ts"] for r in records if r.get("ts"))
    if not ts:
        return []
    gaps = []
    for a, b in zip(ts, ts[1:]):
        if b - a > min_gap:
            gaps.append((a, b))
    last_complete_hour = int(now // 3600) * 3600
    if last_complete_hour - ts[-1] > min_gap:
        gaps.append((ts[-1], last_complete_hour))
    floor = now - cap_days * 86400
    return [(max(a, floor), b) for a, b in gaps if b > floor]


def bf_missing_hours(records, gaps):
    """Hour buckets (epoch starts) inside gaps with no record at all.
    A bucket with any live record is left untouched."""
    covered = {int(r["ts"] // 3600) * 3600 for r in records if r.get("ts")}
    missing = []
    for a, b in gaps:
        h = int(a // 3600) * 3600
        if h < a:
            h += 3600
        while h + 3600 <= b + 1:
            if h not in covered:
                missing.append(h)
            h += 3600
    return sorted(set(missing))


def bf_incomplete_hours(records, now=None, cap_days=BF_CAP_DAYS):
    """Backfilled hour buckets still missing a half: {hour: {"pv": bool,
    "home": bool}} of what is NEEDED. A Sense-first record (pv null) or a
    production-only record (home null) stays a target until the other
    cloud fills it; buckets with any live record are never targets.
    Provisional Sense production (pv_source sense_cloud) still counts
    as pv-needed: SunStrong remains the authoritative source and will
    supersede it. Capped to the most recent cap_days, completed hours
    only."""
    now = now or time.time()
    floor = now - cap_days * 86400
    live_hours = {int(r["ts"] // 3600) * 3600 for r in records
                  if r.get("ts") and not r.get("backfill")}
    have = {}
    for r in records:
        if not r.get("ts") or not r.get("backfill"):
            continue
        h = int(r["ts"] // 3600) * 3600
        slot = have.setdefault(h, {"pv": False, "home": False})
        if (r.get("pv_kwh") is not None or r.get("pv_kw") is not None) \
                and r.get("pv_source") != "sense_cloud":
            slot["pv"] = True
        if r.get("home_kwh") is not None or r.get("home_kw") is not None:
            slot["home"] = True
    return {h: {"pv": not v["pv"], "home": not v["home"]}
            for h, v in have.items()
            if h >= floor and h + 3600 <= now + 1
            and h not in live_hours and not (v["pv"] and v["home"])}


def bf_target_hours(records, gaps, now=None):
    """All hour buckets a run should try to fill: {hour: {"pv": need,
    "home": need}}. Empty buckets inside >2h gaps need both halves;
    incomplete backfilled buckets need only their missing half; an empty
    bucket sandwiched between backfilled hours (both clouds failed that
    one hour) is a target too, even though its timestamp gap is exactly
    2h and bf_find_gaps would not flag it."""
    now = now or time.time()
    targets = {h: {"pv": True, "home": True}
               for h in bf_missing_hours(records, gaps)}
    for h, need in bf_incomplete_hours(records, now=now).items():
        slot = targets.setdefault(h, {"pv": False, "home": False})
        slot["pv"] = slot["pv"] or need["pv"]
        slot["home"] = slot["home"] or need["home"]
    floor = now - BF_CAP_DAYS * 86400
    live_hours = {int(r["ts"] // 3600) * 3600 for r in records
                  if r.get("ts") and not r.get("backfill")}
    bf_hours = sorted({int(r["ts"] // 3600) * 3600 for r in records
                       if r.get("ts") and r.get("backfill")})
    for a, b in zip(bf_hours, bf_hours[1:]):
        h = a + 3600
        while h < b:
            if h >= floor and h not in live_hours:
                targets.setdefault(h, {"pv": True, "home": True})
            h += 3600
    return targets


def _bf_short_error(err):
    """Compact form of a backfill error for partial-status wording,
    e.g. 'login failed (HTTP 500, OKTASIGNIN5001)'."""
    text = str(err)
    m_http = re.search(r"HTTP (\d+)", text)
    m_code = re.search(r"code=([A-Za-z0-9_-]+)", text)
    if m_http and "login" in text:
        bits = [f"HTTP {m_http.group(1)}"]
        if m_code:
            bits.append(m_code.group(1))
        return "login failed (" + ", ".join(bits) + ")"
    return text[:160]


_bf_session = None
_bf_last_transport = ""


def _bf_post(url, payload, headers=None):
    """POST JSON, return (status, parsed_json).

    Transport matches the reference downloader's behavior: a persistent
    curl_cffi Session with Chrome impersonation (TLS fingerprint + the
    matching genuine Chrome User-Agent/headers it sets itself; we add
    only Accept + Content-Type, never a custom UA) when curl_cffi is
    installed. v2.9.8 used one-shot curl_cffi posts, and plain urllib
    when curl_cffi was missing; the auth host answered HTTP 500 live,
    so both divergences from the reference are removed/flagged here:
    session reuse for every backfill call, and the urllib fallback now
    identifies itself in error messages so a failure is diagnosable.
    Tests replace _bf_transport."""
    global _bf_session, _bf_last_transport
    if _bf_transport is not None:
        _bf_last_transport = "stub"
        return _bf_transport(url, payload, headers or {})
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    hdrs.update(headers or {})
    try:
        from curl_cffi import requests as _cr
    except ImportError:
        _cr = None
    if _cr is not None:
        _bf_last_transport = "curl_cffi"
        try:
            if _bf_session is None:
                _bf_session = _cr.Session(impersonate="chrome")
                _bf_session.headers.update({"Accept": "application/json"})
            r = _bf_session.post(url, json=payload, headers=hdrs, timeout=45)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, {}
        except Exception as e:
            _bf_session = None
            raise BackfillError(f"SunStrong request failed: {str(e)[:160]}")
    _bf_last_transport = "urllib (curl_cffi not installed)"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={**hdrs, "User-Agent":
                                          "Mozilla/5.0 (Linux; Android 14; Pixel 8) "
                                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                                          "Chrome/126.0.0.0 Mobile Safari/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        raise BackfillError(
            f"SunStrong request failed ({str(e)[:120]}). If this keeps "
            "happening, install the optional TLS helper in Terminal: "
            "pip3 install --user curl_cffi")


def _bf_error_detail(data):
    """Short sanitized detail from an error body: only known error
    code/message fields, truncated. Never echoes credentials/tokens."""
    if not isinstance(data, dict):
        return ""
    parts = []
    for k in ("error", "errorCode", "error_code", "code", "message",
              "errorMessage", "error_description", "detail", "title"):
        v = data.get(k)
        if isinstance(v, (str, int)) and str(v).strip():
            parts.append(f"{k}={str(v).strip()[:120]}")
    return "; ".join(parts)[:200]


def _bf_jwt_claims(token):
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg))
    except Exception:
        return {}


def bf_login(username, password):
    global _bf_session
    # A pasted username often carries stray whitespace; passwords are
    # sent exactly as typed.
    username = (username or "").strip()
    status, data = _bf_post(BF_AUTH_URL,
                            {"username": username, "password": password})
    if status >= 500:
        # One retry on a fresh session: a 5xx is a server/request-side
        # rejection (or transient), not a credential verdict.
        _bf_session = None
        time.sleep(BF_LOGIN_RETRY_SECONDS)
        status, data = _bf_post(BF_AUTH_URL,
                                {"username": username, "password": password})
    if status != 200 or not (data or {}).get("access_token"):
        detail = _bf_error_detail(data)
        suffix = (f" [{detail}]" if detail else "") + \
            f" (transport: {_bf_last_transport or 'unknown'})"
        if status in (400, 401, 403):
            raise BackfillError(
                f"SunStrong login rejected (HTTP {status}) — check the "
                "username and password in Settings → History backfill card."
                + suffix)
        raise BackfillError(
            f"SunStrong login failed (HTTP {status}) — this is a "
            "server-side rejection, not necessarily your password. "
            "Try again in a few minutes; if it persists, the detail "
            "below identifies it." + suffix)
    token = data["access_token"]
    claims = _bf_jwt_claims(token)
    party = claims.get("partyId") or claims.get("party_id")
    if not party:
        raise BackfillError("SunStrong login worked but the token carried "
                            "no account id; cannot list sites.")
    return token, party


def _bf_gql(token, query, variables, operation):
    status, data = _bf_post(
        BF_GRAPHQL_URL,
        {"query": query, "variables": variables, "operationName": operation},
        {"Authorization": f"Bearer {token}"})
    if status in (401, 403):
        raise BackfillError(f"SunStrong data request rejected (HTTP {status}).")
    if (data or {}).get("errors"):
        raise BackfillError("SunStrong data error: "
                            + json.dumps(data["errors"])[:200])
    return (data or {}).get("data") or {}


_BF_Q_SITES = ("query FetchUserSites($partyId: String!) { party(partyId: $partyId) "
               "{ sites { siteKey timezone } } }")
_BF_Q_POWER = ("query FetchPowerData($interval: String!, $end: String!, "
               "$start: String!, $siteKey: String!) { power(interval: $interval, "
               "end: $end, start: $start, siteKey: $siteKey) { powerDataSeries "
               "{ powerProduction: production powerConsumption: consumption "
               "powerGrid: grid } } }")
_BF_Q_PANELS = ("query Panels($date: String!, $siteKey: String!) { "
                "panels(date: $date, siteKey: $siteKey) { "
                "siteHourlyPowerProduction { timestamp value } "
                "panels { serialNumber hourlyData { timestamp power energy } } } }")


def bf_sites(token, party_id):
    data = _bf_gql(token, _BF_Q_SITES, {"partyId": party_id}, "FetchUserSites")
    return ((data.get("party") or {}).get("sites")) or []


def bf_fetch_premium(token, site_key, tz, start_epoch, end_epoch):
    """System hourly production/consumption (premium). Returns
    {hour_epoch: {pv_kwh, home_kwh}} or {} on the free tier, where the
    endpoint answers with empty/zero series. Hourly kW values equal the
    hour's kWh. Chunked at 3 days, the API's comfortable window."""
    out = {}
    cursor = datetime.fromtimestamp(start_epoch, tz).replace(
        minute=0, second=0, microsecond=0)
    end_dt = datetime.fromtimestamp(end_epoch, tz)
    while cursor < end_dt:
        chunk_end = min(cursor + timedelta(days=3), end_dt)
        data = _bf_gql(token, _BF_Q_POWER,
                       {"siteKey": site_key, "interval": "hour",
                        "start": cursor.strftime("%Y-%m-%dT%H:%M:%S"),
                        "end": chunk_end.strftime("%Y-%m-%dT%H:%M:%S")},
                       "FetchPowerData")
        series = ((data.get("power") or {}).get("powerDataSeries")) or {}
        seen = set()
        for field, key in (("pv_kwh", "powerProduction"),
                           ("home_kwh", "powerConsumption")):
            for pt in series.get(key) or []:
                if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                    continue
                epoch = _bf_parse_ts(pt[0], tz, seen)
                if epoch is None or pt[1] is None:
                    continue
                hour = int(epoch // 3600) * 3600
                out.setdefault(hour, {})[field] = float(pt[1])
        cursor = chunk_end
        time.sleep(BF_PACE_SECONDS)
    if not any((v.get("pv_kwh") or 0) > 0 for v in out.values()):
        return {}          # free tier: empty/zero system series
    return out


def bf_fetch_panels_day(token, site_key, tz, date_str):
    """One site-local day of free-tier production: {hour_epoch: pv_kwh}.
    Prefers the bundled site hourly series; otherwise sums per-panel
    hourly energy (falling back to average power W -> kWh)."""
    data = _bf_gql(token, _BF_Q_PANELS,
                   {"siteKey": site_key, "date": date_str}, "Panels")
    obj = data.get("panels") or {}
    out, seen = {}, set()
    for pt in obj.get("siteHourlyPowerProduction") or []:
        epoch = _bf_parse_ts(pt.get("timestamp"), tz, seen)
        if epoch is None or pt.get("value") is None:
            continue
        out[int(epoch // 3600) * 3600] = float(pt["value"])
    if out:
        return out
    for panel in obj.get("panels") or []:
        seen_panel = set()
        for h in panel.get("hourlyData") or []:
            epoch = _bf_parse_ts(h.get("timestamp"), tz, seen_panel)
            if epoch is None:
                continue
            if h.get("energy") is not None:
                kwh = float(h["energy"])
            elif h.get("power") is not None:
                kwh = float(h["power"]) / 1000.0
            else:
                continue
            hour = int(epoch // 3600) * 3600
            out[hour] = out.get(hour, 0.0) + kwh
    return out


def bf_sense_hourly(hours):
    """Hourly Sense usage+production for past hours via sense_energy
    Scale.HOUR (one call per hour fetches usage, production and grid
    together; usage/production exact, grid split approximate).
    Returns ({hour: {home_kwh, pv_kwh, import_kwh, export_kwh}}, note);
    a field Sense has no value for stays absent."""
    client = _bf_sense_client or _sense_client
    if client is None:
        try:
            from sense_energy import Senseable
        except ImportError:
            return {}, "Sense library not installed; Sense backfill skipped."
        client = Senseable()
        try:
            client.authenticate(config["sense"]["email"],
                                config["sense"]["password"])
        except Exception as e:
            return {}, f"Sense sign-in for backfill failed: {str(e)[:140]}"
    try:
        from sense_energy import Scale
        hour_scale = Scale.HOUR
    except Exception:
        return {}, ("Installed sense_energy is too old for hourly history "
                    "(needs Scale.HOUR, 0.15+): pip3 install --user -U sense_energy")
    from datetime import timezone as _tz
    out = {}
    for hour in hours:
        try:
            client.get_trend_data(hour_scale,
                                  datetime.fromtimestamp(hour, _tz.utc))
            start = client.trend_start(hour_scale)
            if start is not None:
                start_epoch = start.timestamp() if hasattr(start, "timestamp") else None
                if start_epoch is not None and abs(start_epoch - hour) > 60:
                    continue      # API returned a different hour; skip
            def stat(*keys):
                for k in keys:
                    try:
                        v = client.get_stat(hour_scale, k)
                    except Exception:
                        v = None
                    if v is not None:
                        return float(v)
                return None
            home = stat("usage", "consumption")
            pv = stat("production")
            if home is None and pv is None:
                continue
            row = {}
            if home is not None:
                row["home_kwh"] = home
            if pv is not None:
                row["pv_kwh"] = pv
            imp, exp = stat("from_grid"), stat("to_grid")
            if imp is not None:
                row["import_kwh"] = imp
            if exp is not None:
                row["export_kwh"] = exp
            out[hour] = row
        except Exception:
            continue
        time.sleep(BF_PACE_SECONDS)
    return out, ""


def bf_build_records(missing, premium, panel_prod, sense):
    """Merge sources into hourly history records. Premium system data
    wins; otherwise SunStrong panel production, then provisional Sense
    production, + Sense consumption.
    Grid import/export are hourly-net approximations (labelled in the
    record) unless Sense supplied its own split. Nothing is fabricated:
    a field with no source stays null."""
    records = []
    for hour in missing:
        prem = premium.get(hour) or {}
        srow = sense.get(hour) or {}
        pv = prem.get("pv_kwh", panel_prod.get(hour, srow.get("pv_kwh")))
        home = prem.get("home_kwh", srow.get("home_kwh"))
        if pv is None and home is None:
            continue
        imp = exp = None
        if "home_kwh" not in prem and ("import_kwh" in srow or "export_kwh" in srow):
            imp, exp = srow.get("import_kwh"), srow.get("export_kwh")
        elif pv is not None and home is not None:
            imp, exp = max(home - pv, 0.0), max(pv - home, 0.0)
        records.append({
            "ts": hour,
            "pv_kw": round(pv, 4) if pv is not None else None,
            "home_kw": round(home, 4) if home is not None else None,
            "grid_kw": (round(pv - home, 4)
                        if pv is not None and home is not None else None),
            "pv_kwh": round(pv, 4) if pv is not None else None,
            "home_kwh": round(home, 4) if home is not None else None,
            "import_kwh": round(imp, 4) if imp is not None else None,
            "export_kwh": round(exp, 4) if exp is not None else None,
            "pv_lifetime_kwh": None, "home_lifetime_kwh": None,
            "net_lifetime_kwh": None,
            "pv_source": ("sunstrong_premium" if "pv_kwh" in prem
                          else "sunstrong_cloud" if hour in panel_prod
                          else "sense_cloud" if pv is not None else None),
            "home_source": ("sunstrong_premium" if "home_kwh" in prem
                            else "sense_cloud" if home is not None else None),
            "backfill": True, "resolution": "hour",
        })
    return records


def bf_candidates(hours, premium, panel_prod, sense):
    """Per-hour values offered by the clouds this run:
    {hour: {pv, home, imp, exp, pv_source, home_source}} (kWh floats or
    None). Same source precedence as bf_build_records."""
    out = {}
    for hour in hours:
        prem = premium.get(hour) or {}
        srow = sense.get(hour) or {}
        pv = prem.get("pv_kwh", panel_prod.get(hour, srow.get("pv_kwh")))
        home = prem.get("home_kwh", srow.get("home_kwh"))
        if pv is None and home is None:
            continue
        imp = exp = None
        if "home_kwh" not in prem and ("import_kwh" in srow or "export_kwh" in srow):
            imp, exp = srow.get("import_kwh"), srow.get("export_kwh")
        elif pv is not None and home is not None:
            imp, exp = max(home - pv, 0.0), max(pv - home, 0.0)
        out[hour] = {
            "pv": pv, "home": home, "imp": imp, "exp": exp,
            "pv_source": ("sunstrong_premium" if "pv_kwh" in prem
                          else "sunstrong_cloud" if hour in panel_prod
                          else "sense_cloud" if pv is not None else None),
            "home_source": ("sunstrong_premium" if "home_kwh" in prem
                            else "sense_cloud" if home is not None else None),
        }
    return out


def _bf_apply_candidates(candidates):
    """Write candidate values into history, merging into existing
    backfilled records instead of skipping occupied buckets: only null
    fields are filled, non-null live/cloud values are never overwritten,
    and buckets holding live records are left untouched. New hours are
    appended; a merge rewrites the file atomically (temp + os.replace)
    under the history lock so collector appends cannot be lost.
    Provisional Sense pv (pv_source sense_cloud) is the one exception
    to never-overwrite: a SunStrong candidate supersedes it (counted as
    pv_superseded). Live/PVS/SunStrong pv is never overwritten.
    Returns counts {added, merged, pv_filled, pv_sense_filled,
    pv_sunstrong_filled, pv_superseded, home_filled}."""
    counts = {"added": 0, "merged": 0, "pv_filled": 0, "pv_sense_filled": 0,
              "pv_sunstrong_filled": 0, "pv_superseded": 0, "home_filled": 0}
    if not candidates:
        return counts
    with _history_lock:
        records = read_history()
        live_hours = {int(r["ts"] // 3600) * 3600 for r in records
                      if r.get("ts") and not r.get("backfill")}
        bf_by_hour = {}
        for r in records:
            if r.get("ts") and r.get("backfill"):
                bf_by_hour.setdefault(int(r["ts"] // 3600) * 3600,
                                      []).append(r)
        added, drop_ids, rewrite = [], set(), False
        for hour in sorted(candidates):
            if hour in live_hours:
                continue
            c = candidates[hour]
            existing = bf_by_hour.get(hour)
            if not existing:
                rec = {
                    "ts": hour,
                    "pv_kw": round(c["pv"], 4) if c["pv"] is not None else None,
                    "home_kw": round(c["home"], 4) if c["home"] is not None else None,
                    "grid_kw": (round(c["pv"] - c["home"], 4)
                                if c["pv"] is not None and c["home"] is not None
                                else None),
                    "pv_kwh": round(c["pv"], 4) if c["pv"] is not None else None,
                    "home_kwh": round(c["home"], 4) if c["home"] is not None else None,
                    "import_kwh": round(c["imp"], 4) if c["imp"] is not None else None,
                    "export_kwh": round(c["exp"], 4) if c["exp"] is not None else None,
                    "pv_lifetime_kwh": None, "home_lifetime_kwh": None,
                    "net_lifetime_kwh": None,
                    "pv_source": c["pv_source"] or "sense_cloud",
                    "home_source": c["home_source"],
                    "backfill": True, "resolution": "hour",
                }
                added.append(rec)
                counts["added"] += 1
                if c["pv"] is not None:
                    counts["pv_filled"] += 1
                    counts["pv_sense_filled" if c["pv_source"] == "sense_cloud"
                           else "pv_sunstrong_filled"] += 1
                counts["home_filled"] += 1 if c["home"] is not None else 0
                continue
            rec = existing[0]
            changed = False
            # Fold any duplicate backfill records for this hour into the
            # first (null fields only), then drop the duplicates.
            for dup in existing[1:]:
                for k, v in dup.items():
                    if rec.get(k) is None and v is not None:
                        rec[k] = v
                        changed = True
                drop_ids.add(id(dup))
                rewrite = True
            pv_absent = rec.get("pv_kwh") is None and rec.get("pv_kw") is None
            supersede = (not pv_absent
                         and rec.get("pv_source") == "sense_cloud"
                         and c["pv"] is not None
                         and c["pv_source"] in ("sunstrong_cloud",
                                                "sunstrong_premium"))
            if (pv_absent or supersede) and c["pv"] is not None:
                rec["pv_kw"] = rec["pv_kwh"] = round(c["pv"], 4)
                rec["pv_source"] = c["pv_source"]
                counts["pv_filled"] += 1
                counts["pv_sense_filled" if c["pv_source"] == "sense_cloud"
                       else "pv_sunstrong_filled"] += 1
                if supersede:
                    counts["pv_superseded"] += 1
                    # Grid values derived from the provisional pv are
                    # stale; recompute below from authoritative pv.
                    rec["grid_kw"] = None
                    if c["pv_source"] == "sunstrong_premium":
                        if c["imp"] is not None:
                            rec["import_kwh"] = round(c["imp"], 4)
                        if c["exp"] is not None:
                            rec["export_kwh"] = round(c["exp"], 4)
                changed = True
            if rec.get("home_kwh") is None and rec.get("home_kw") is None \
                    and c["home"] is not None:
                rec["home_kw"] = rec["home_kwh"] = round(c["home"], 4)
                rec["home_source"] = c["home_source"]
                counts["home_filled"] += 1
                changed = True
            pv = rec.get("pv_kwh") if rec.get("pv_kwh") is not None \
                else rec.get("pv_kw")
            home = rec.get("home_kwh") if rec.get("home_kwh") is not None \
                else rec.get("home_kw")
            if rec.get("import_kwh") is None and c["imp"] is not None:
                rec["import_kwh"] = round(c["imp"], 4)
                changed = True
            if rec.get("export_kwh") is None and c["exp"] is not None:
                rec["export_kwh"] = round(c["exp"], 4)
                changed = True
            if pv is not None and home is not None:
                if rec.get("import_kwh") is None:
                    rec["import_kwh"] = round(max(home - pv, 0.0), 4)
                    changed = True
                if rec.get("export_kwh") is None:
                    rec["export_kwh"] = round(max(pv - home, 0.0), 4)
                    changed = True
                if rec.get("grid_kw") is None:
                    rec["grid_kw"] = round(pv - home, 4)
                    changed = True
            if changed:
                counts["merged"] += 1
                rewrite = True
        if rewrite:
            keep = [r for r in records if id(r) not in drop_ids] + added
            keep.sort(key=lambda r: r.get("ts", 0))
            tmp = f"{HISTORY_PATH}.tmp-{os.getpid()}"
            try:
                with open(tmp, "w") as f:
                    for r in keep:
                        f.write(json.dumps(r) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, HISTORY_PATH)
            except Exception:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
        elif added:
            with open(HISTORY_PATH, "a") as f:
                for r in added:
                    f.write(json.dumps(r) + "\n")
    return counts


def bf_fetch_sunstrong(cfg, hours, need_pv_hours):
    """SunStrong half of a run: (premium, panel_prod, notes).
    Raises BackfillError when production could not be fetched at all;
    per-day panel failures with some data returned ride along as notes."""
    token, party = bf_login(cfg["sunstrong_username"],
                            cfg["sunstrong_password"])
    sites = bf_sites(token, party)
    if not sites:
        raise BackfillError("No sites on this SunStrong account.")
    site = next((s for s in sites
                 if s.get("siteKey") == cfg.get("site_key")), sites[0])
    tz = _bf_tz(cfg.get("timezone") or site.get("timezone") or "")
    notes, premium = [], {}
    try:
        premium = bf_fetch_premium(token, site["siteKey"], tz,
                                   hours[0], hours[-1] + 3600)
    except BackfillError as e:
        notes.append(str(e))
    panel_prod = {}
    if not premium and need_pv_hours:
        dates = sorted({datetime.fromtimestamp(h, tz).strftime("%Y-%m-%d")
                        for h in need_pv_hours})
        errors = []
        for d in dates:
            try:
                panel_prod.update(bf_fetch_panels_day(
                    token, site["siteKey"], tz, d))
            except BackfillError as e:
                errors.append(f"{d}: {e}")
            time.sleep(BF_PACE_SECONDS)
        if errors and not panel_prod:
            raise BackfillError("; ".join(notes + errors)[:300])
        notes.extend(errors)
    return premium, panel_prod, notes


def bf_status():
    cfg = config.get("backfill") or {}
    try:
        import curl_cffi  # noqa: F401
        curl_ok = True
    except Exception:
        curl_ok = False
    return {**_bf_state,
            "enabled": bool(cfg.get("enabled")),
            "configured": bool(cfg.get("sunstrong_username")
                               and cfg.get("sunstrong_password")),
            "curl_cffi": curl_ok}


def bf_run(manual=False):
    """One backfill pass. Background thread only; never blocks collectors.

    Partial by design (v2.9.10): the SunStrong and Sense halves are
    independent — either failing (e.g. SunStrong auth HTTP 500
    OKTASIGNIN5001, live 2026-12-30) records its error and the other
    half still backfills, merging into any existing hourly records.
    Sense also fills production provisionally (v2.9.16); those hours
    stay SunStrong-pending until SunStrong supersedes them, but are
    not re-fetched from Sense. Incomplete hours stay targets, so the
    next run retries only what is missing. Alert log only when both
    halves fail; a partial run is info + status."""
    if not _bf_lock.acquire(blocking=False):
        return {"ok": False, "error": "backfill already running"}
    _bf_state.update({"running": True, "error": "", "detail": ""})
    try:
        cfg = config.get("backfill") or {}
        if not cfg.get("enabled") and not manual:
            return {"ok": False, "error": "backfill disabled"}
        sun_cfg = bool(cfg.get("sunstrong_username")
                       and cfg.get("sunstrong_password"))
        scfg = config.get("sense") or {}
        sense_cfg = bool(scfg.get("enabled") and scfg.get("email")
                         and scfg.get("password"))
        if not sun_cfg and not sense_cfg:
            raise BackfillError(
                "Enter your SunStrong username and password in Settings "
                "→ History backfill, or configure Sense, first.")
        records = read_history()
        gaps = bf_find_gaps(records)
        targets = bf_target_hours(records, gaps)
        if not targets:
            _bf_state.update({"last_run": time.time(), "added": 0,
                              "detail": "No missing or incomplete hours "
                                        "found."})
            return {"ok": True, "added": 0}
        hours = sorted(targets)
        need_pv = [h for h in hours if targets[h]["pv"]]
        need_home = [h for h in hours if targets[h]["home"]]
        # Sense production is fetched only where pv is absent entirely;
        # hours already holding provisional Sense pv are SunStrong-
        # pending but must not be re-fetched from Sense.
        pv_present = {int(r["ts"] // 3600) * 3600 for r in records
                      if r.get("ts") and r.get("backfill")
                      and (r.get("pv_kwh") is not None
                           or r.get("pv_kw") is not None)}
        need_pv_sense = [h for h in need_pv if h not in pv_present]
        provisional_existing = len(need_pv) - len(need_pv_sense)
        sense_hours = sorted(set(need_home) | set(need_pv_sense))

        premium, panel_prod, sense = {}, {}, {}
        sun_error = sense_error = ""
        notes = []
        sun_attempted = sun_cfg and bool(hours)
        if sun_attempted:
            try:
                premium, panel_prod, sun_notes = bf_fetch_sunstrong(
                    cfg, hours, need_pv)
                notes.extend(sun_notes)
                if not premium and not panel_prod and need_pv:
                    sun_error = ("SunStrong returned no production data "
                                 "for the missing hours.")
            except Exception as e:
                sun_error = str(e)
        sun_pv_hours = {h for h in hours
                        if h in panel_prod
                        or (premium.get(h) or {}).get("pv_kwh") is not None}
        sense_hours = [h for h in sense_hours
                       if h in need_home or h not in sun_pv_hours]
        sense_attempted = sense_cfg and bool(sense_hours)
        if sense_attempted:
            try:
                sense, note = bf_sense_hourly(sense_hours)
                if note:
                    sense_error = note
                elif not sense:
                    sense_error = ("Sense returned no hourly data for "
                                   "the missing hours.")
            except Exception as e:
                sense_error = f"Sense hourly fetch failed: {str(e)[:160]}"

        counts = _bf_apply_candidates(
            bf_candidates(hours, premium, panel_prod, sense))

        parts, pending = [], []
        sense_bits = []
        if counts["home_filled"] and sense:
            sense_bits.append(f"{counts['home_filled']} consumption")
        if counts["pv_sense_filled"]:
            sense_bits.append(f"{counts['pv_sense_filled']} production "
                              f"(provisional)")
        if sense_bits:
            parts.append("Sense backfilled " + " + ".join(sense_bits)
                         + " hours")
        elif counts["home_filled"]:
            parts.append(f"SunStrong premium consumption backfilled "
                         f"{counts['home_filled']} hours")
        elif not need_home and need_pv:
            parts.append("Sense consumption already present")
        if counts["pv_sunstrong_filled"]:
            sup = (f" ({counts['pv_superseded']} provisional Sense "
                   f"values superseded)" if counts["pv_superseded"] else "")
            parts.append(f"SunStrong production backfilled "
                         f"{counts['pv_sunstrong_filled']} hours{sup}")
        elif not need_pv and need_home:
            parts.append("SunStrong production already present")
        sun_pending = counts["pv_sunstrong_filled"] < len(need_pv)
        provisional = counts["pv_sense_filled"] + provisional_existing
        if sun_error and sun_pending:
            pending.append("SunStrong production pending — "
                           + _bf_short_error(sun_error)
                           + (" (Sense production values provisional)"
                              if provisional else "")
                           + "; will retry on next run")
        elif not sun_cfg and sun_pending:
            pending.append("SunStrong production not configured — enter "
                           "your SunStrong login in Settings → History backfill card"
                           + (" (Sense production values provisional)"
                              if provisional else ""))
        remain_home = len(need_home) - counts["home_filled"]
        remain_pv_sense = len(need_pv_sense) - counts["pv_filled"]
        if sense_error and (remain_home > 0 or remain_pv_sense > 0):
            what = ("consumption + production"
                    if remain_home > 0 and remain_pv_sense > 0
                    else "production" if remain_pv_sense > 0
                    else "consumption")
            pending.append(f"Sense {what} pending — "
                           + _bf_short_error(sense_error)
                           + "; will retry on next run")
        elif not sense_cfg and (remain_home > 0 or remain_pv_sense > 0):
            pending.append("Sense consumption/production not configured"
                           if remain_home > 0 and remain_pv_sense > 0
                           else "Sense consumption not configured"
                           if remain_home > 0 else
                           "Sense production not configured")
        detail = "; ".join(parts + pending) + "."
        if notes:
            detail += " Notes: " + " ".join(notes)[:300]
        touched = counts["added"] + counts["merged"]
        half_ok = bool(parts) or (sun_attempted and not sun_error) \
            or (sense_attempted and not sense_error)
        if not half_ok:
            # Nothing could be fetched: status error with the full
            # error wording (partial runs use the compact form); alert
            # only when both halves were attempted and both failed.
            full = "; ".join([e for e in (sun_error, sense_error) if e]
                             + [p for p in pending
                                if "not configured" in p]) + "."
            _bf_state.update({"last_run": time.time(), "added": 0,
                              "error": full[:400]})
            level = "alert" if (sun_error and sense_error) else "info"
            log_event(level, "history backfill failed: " + full[:300])
            return {"ok": False, "error": full[:400]}
        _bf_state.update({"last_run": time.time(), "added": touched,
                          "detail": detail})
        log_event("info", "history backfill: " + detail)
        return {"ok": True, "added": touched, "detail": detail}
    except BackfillError as e:
        _bf_state.update({"last_run": time.time(), "added": 0,
                          "error": str(e)[:300]})
        log_event("alert", f"history backfill failed: {str(e)[:200]}")
        return {"ok": False, "error": str(e)[:300]}
    except Exception as e:
        _bf_state.update({"last_run": time.time(), "added": 0,
                          "error": f"unexpected: {str(e)[:200]}"})
        log_event("alert", f"history backfill failed: {str(e)[:200]}")
        return {"ok": False, "error": str(e)[:300]}
    finally:
        _bf_state["running"] = False
        _bf_lock.release()


def bf_start(manual=False):
    if _bf_state["running"]:
        return {"ok": False, "error": "backfill already running"}
    threading.Thread(target=bf_run, kwargs={"manual": manual},
                     daemon=True).start()
    return {"ok": True, "started": True}


def bf_startup():
    time.sleep(20)      # let collectors settle; gaps are computed fresh
    if (config.get("backfill") or {}).get("enabled"):
        bf_run(manual=False)


# ---------------- HTTP ----------------

def public_config():
    c = json.loads(json.dumps(config))
    c["serial_set"] = bool(c.pop("serial", ""))
    if c.get("email"):
        c["email"]["password_set"] = bool(c["email"].pop("password", ""))
    if c.get("sense"):
        c["sense"]["password_set"] = bool(c["sense"].pop("password", ""))
    if c.get("backfill"):
        c["backfill"]["password_set"] = bool(c["backfill"].pop("sunstrong_password", ""))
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
            # Backfilled hourly records store energy (kWh for the hour =
            # average kW); fall back to it so older kWh-only records
            # still plot. Labelled backfill for the tooltip.
            def _kw(r, kw_key, kwh_key):
                v = r.get(kw_key)
                return v if v is not None else r.get(kwh_key)
            series = [{"ts": r["ts"], "pv_kw": _kw(r, "pv_kw", "pv_kwh"),
                       "home_kw": _kw(r, "home_kw", "home_kwh"),
                       "grid_kw": r.get("grid_kw"),
                       "backfill": bool(r.get("backfill"))}
                      for r in pts[::step]]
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
        if path == "/api/backfill/status":
            return self._json(bf_status())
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
            old_mode = pvs_connection_mode()
            keep_serial = config.get("serial")
            keep_pw = config["email"].get("password")
            keep_sense_pw = (config.get("sense") or {}).get("password")
            keep_bf_pw = (config.get("backfill") or {}).get("sunstrong_password")
            deep_merge(config, data)
            if not data.get("serial"):
                config["serial"] = keep_serial
            if not (data.get("email") or {}).get("password"):
                config["email"]["password"] = keep_pw
            if not (data.get("sense") or {}).get("password"):
                config["sense"]["password"] = keep_sense_pw
            if not (data.get("backfill") or {}).get("sunstrong_password"):
                config.setdefault("backfill", {})["sunstrong_password"] = keep_bf_pw
            save_config_file()
            if (config.get("host") != old_host
                    or config.get("serial") != old_serial
                    or pvs_connection_mode() != old_mode):
                _client = None
                restart_pvs_collectors()
            night_quiet_tick()
            log_event("info", "settings saved")
            ok = poll_once(manual=True)
            return self._json({"ok": True, "connected": state["connected"],
                               "polled": ok,
                               "next_poll_after": state.get("next_poll_after") or None,
                               "last_error": state["last_error"]})
        if self.path == "/api/config/import":
            keep_serial = config.get("serial")
            keep_bf_pw = (config.get("backfill") or {}).get("sunstrong_password")
            deep_merge(config, data)
            if not data.get("serial"):
                config["serial"] = keep_serial
            if not (data.get("backfill") or {}).get("sunstrong_password"):
                config.setdefault("backfill", {})["sunstrong_password"] = keep_bf_pw
            save_config_file()
            restart_pvs_collectors()
            log_event("info", "configuration imported")
            return self._json({"ok": True})
        if self.path == "/api/backfill/run":
            return self._json(bf_start(manual=True))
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
    log_night_quiet_startup()
    log_event("info", f"Energy Dashboard v2.9.25 candidate (gentle PVS6 polling or WebSocket stream with bounded 60s fast reconnect, night quiet hours sunset-to-sunrise by forecast ZIP, Sense solar fallback, PVS6 + Sense instrument table, slim capacity bar, SunStrong/Sense history backfill, settings status cards, polished, forecast disk cache + Open-Meteo fallback, header status icons, documentation/help update) starting on port {PORT}")
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=pvs_ws_collector, daemon=True).start()
    threading.Thread(target=pvs_ws_watchdog, daemon=True).start()
    threading.Thread(target=sense_streamer, daemon=True).start()
    threading.Thread(target=bf_startup, daemon=True).start()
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
