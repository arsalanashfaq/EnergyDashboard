# Energy Dashboard

A local-first home energy dashboard for a SunPower PVS6 solar gateway and a
Sense home energy monitor. It runs entirely on your own machine (Python 3
standard library only for the server itself), talks to the PVS6 over your
LAN, optionally merges live Sense data, and stores all history locally.

![version](https://img.shields.io/badge/version-2.9.25-blue)

![Energy Dashboard overview — live solar, home and grid instrument table with capacity bar](screenshot.png)

## Features

- **Overview** — live solar / home / grid in an instrument table with one
  row per meter (PVS6 and, when Sense is enabled in Settings, Sense),
  source-labelled values, capacity bar, seasonal hero backgrounds,
  production vs consumption chart, solar forecast strip
- **Live** — current values, gateway status + latency, per-panel watts,
  gateway connectivity test
- **History** — day / week / month / year views, daily totals and peaks,
  a production-vs-consumption chart with checkboxes to show either series
  or both, CSV export. Import/export totals skip record gaps over
  30 minutes, so a gateway outage doesn't invent phantom grid energy
- **History backfill** — fills gaps (dashboard off, gateway down) with
  hourly data: production from the SunStrong cloud (free tier per-panel
  hourly works; premium system data is auto-detected) and consumption +
  provisional production from Sense hourly history. Records are
  source-labelled, only empty hours are filled, Sense production values
  are provisional and are superseded by SunStrong values when those
  arrive, and a failure on one side never blocks the other
- **Devices** — per-inverter status, contribution and semicircular gauges,
  underperforming / stale / missing-inverter detection
- **Two PVS6 connection modes** (Settings → PVS6 gateway card):
  - **Gentle polling** — livedata at most every 15 minutes and the full
    device list at most hourly, with 15/30/60-minute failure backoff and
    no repeated logins, so a fragile gateway web server is touched as
    little as possible
  - **WebSocket stream** — the PVS6's 1-second telemetry push stream
    (firmware with telemetry support), with a 30-second ping heartbeat
    and stale detection; no livedata polling while the stream is
    healthy, device list still hourly. If the stream goes stale after
    being healthy, the dashboard reconnects after 60 seconds (bounded
    fast reconnect: at most 12 per hour, then a 15-minute retry; if
    connecting itself fails it backs off 15/30/60 minutes instead)
  - **Night rest (sunset to sunrise)** — optional, on by default: if
    you're facing gateway issues, this setting prevents polling during
    night time (sunset to sunrise, based on your ZIP code). It
    doesn't impact Sense, which keeps home and grid live overnight
  - Either way, if the gateway is down and Sense is configured, live
    solar falls back to Sense (source-labelled); panel data stays
    last-known
- **Sense** — live device list, appliance costs (day / week / month /
  billing cycle), Always On and Other breakdown, today-by-hour bars,
  power-quality log, and a **Sense audit** that reviews Sense's detected
  devices: draw signature guesses, generic-name / ghost / duplicate /
  merge-candidate / implausible-label flags, a Sense-app fix-it checklist,
  and a live identification test (Sense's API is read-only, so fixes
  happen in the Sense app; corrected labels are kept locally)
- **Forecast** — forecast-vs-actual comparison for the last 10 days with
  honest gap labelling (missing days show "no data", partial days are
  marked partial, accuracy is computed only over completed days),
  Forecast.Solar estimate for today/tomorrow, Open-Meteo based week/month
  estimates. The last good forecast is cached on disk (served across
  restarts), rate-limit responses back off instead of retrying, and a
  labelled Open-Meteo estimate stands in when Forecast.Solar is
  unavailable
- **Alerts** — gateway offline, low production, inverter issues, Sense
  appliance finished / long-running; banner, email (SMTP) and webhook
  (incl. Home Assistant)
- **Settings** — status cards for the PVS6 gateway, Sense, history
  backfill, and solar forecast, plus a Preferences card (rates, alerts,
  tab order, data). Each card shows whether that piece is working,
  expands to its settings only when you ask, and saves on its own;
  irrelevant fields stay hidden until the feature they belong to is on.
  Gateway and Sense status in the header are compact icon buttons that
  jump straight to the matching card

Accessible on the LAN (binds 0.0.0.0, no login) — designed for a home
network only.

## Quick start

```bash
git clone https://github.com/arsalanashfaq/EnergyDashboard.git
cd EnergyDashboard
python3 server.py
```

Then open http://127.0.0.1:8765 and complete the setup card with your
PVS6's LAN IP and serial number. On macOS you can instead double-click
`start.command`. In Settings → PVS6 gateway card, also enter your expected panel
count, your panels' wattage, and (optionally) your system size in kW —
the capacity bar, panel percentages, and forecast are all driven by those
values; nothing about anyone's array is baked into the code. Add your
ZIP, roof tilt, and panel direction in Settings → Solar forecast card,
and your utility's rate in Settings → Preferences card.

For the Sense integration and SunStrong history backfill, install the
optional dependencies and enter your credentials in Settings:

```bash
pip3 install --user -r requirements.txt
```


## Settings guide

Settings is five status cards. Each card shows whether that piece is
working, expands to its fields with **Configure**, and saves on its own
(a ● unsaved badge marks edits not yet saved; other cards keep their
edits). The **?** on each card explains every field in plain language.
The Gateway and Sense icons in the header show connection status and
jump straight to their card.

- **PVS6 gateway** — gateway IP and serial, connection mode (below),
  night rest toggle (below), system size / panel rating / expected
  panels (these drive the capacity bar, panel percentages, and
  forecast).
- **Sense home monitor** — Sense login, which meter measures home
  usage (Sense, with automatic PVS6 fallback, or Gateway), and Sense
  update frequency. This is separate from the gateway connection mode.
- **History backfill** — hourly gap filling (below) and its logins.
- **Solar forecast** — ZIP, roof tilt, panel direction.
- **Preferences** — electric rate, fixed charges, billing-cycle day,
  alert rules and delivery (banner / email / webhook), tab order,
  retention, config export/import, diagnostics. Turning email alerts
  off and saving clears the SMTP host and recipient; turning webhooks
  off clears both URLs.

### Connection modes

- **Check every 15 minutes (gentle polling)** — live data at most
  every 15 minutes, device list hourly, 15/30/60-minute backoff after
  failures. Gentlest on the gateway; PVS6 values update in steps.
  Choose this if the gateway has been going offline.
- **Live stream (WebSocket)** — the gateway pushes values about every
  second; no live-data polling. On some gateways the stream goes
  stale after several minutes. Bounded fast reconnect: the dashboard
  detects that (no message for 45 seconds), shows Sense solar
  meanwhile if configured, and reconnects after 60 seconds — at most
  12 fast reconnects per hour, then it falls back to a 15-minute
  retry. If connecting itself fails, it backs off 15/30/60 minutes
  and leaves the gateway alone. Each cycle is logged (connected
  time, frames, gap) so you can judge whether it works; if the
  gateway wedges for longer, switch back to gentle polling.

### Night rest

**Rest gateway at night (sunset to sunrise)** is a toggle on the PVS6
gateway card, on by default. If you're facing gateway issues, use
this setting to prevent polling during night time (sunset to sunrise,
based on your ZIP code). This doesn't impact Sense. Sunset and
sunrise are computed for your forecast ZIP code (Solar forecast
card) — the card summary shows tonight's times so you can check
them. The gateway rests from 30 minutes after sunset until 30
minutes before sunrise: no polling, no live stream, no device-list
fetches, and no gateway-offline alerts. Sense keeps home and grid
live overnight, solar reads ~0, the header Gateway icon shows
resting, and contact resumes before sunrise with a backfill run.
Save & test connection still works on demand while resting. Without
a forecast ZIP, a fixed 6:00 PM–7:00 AM window is used instead.
Turn it off to contact the gateway around the clock.

Either way, grid direction is shown as **grid in** (pulling from the
utility) or **grid out** (exporting excess solar).

### History backfill

On startup (and on demand) gaps over 2 hours in the last 31 days are
filled with hourly cloud data. SunStrong supplies production — free
tier per-panel hourly works, premium system data is auto-detected.
Sense supplies consumption plus provisional production; when SunStrong
production later arrives it replaces the provisional values. Only
empty hours are filled, live records are never overwritten, re-runs
are safe, and each side fails independently with the status line
naming what is still pending.

### Forecast

Forecast.Solar provides today/tomorrow; Open-Meteo radiation extends
the week/month view. The last good forecast is cached on disk and
served across restarts, labelled with its update time. If
Forecast.Solar rate-limits (HTTP 429) the dashboard backs off and
shows the cached forecast or a labelled Open-Meteo estimate.
Forecast-vs-actual grading uses only real Forecast.Solar captures;
missing days show as gaps, never zeros.

## Troubleshooting

- **Gateway offline / stream stale** — check gateway power, network,
  and that its IP hasn't changed (a DHCP reservation helps). Brief
  stale cycles that reconnect on their own after ~60 seconds are the
  bounded fast-reconnect experiment working; check the cycle log
  lines in `collector.log`. If connecting itself fails, the gateway
  wedges for longer, or fast reconnects hit their hourly cap
  routinely, switch the PVS6 card to gentle polling; history
  backfill fills any gaps meanwhile. At night the gateway may simply
  be resting (sunset-to-sunrise night rest, on by default) — the
  header icon and PVS6 card say so, Sense stays live, and contact
  resumes before sunrise.
- **SunStrong backfill login fails (HTTP 500)** — this is a
  server-side rejection that can happen even with correct credentials
  while the phone app still signs in. Sense backfill continues
  independently; production retries on the next run. Resetting the
  password in the SunStrong app and re-entering it in Settings is
  worth trying.
- **Forecast unavailable / HTTP 429** — Forecast.Solar's free tier
  rate-limits. The dashboard now caches on disk and backs off, so
  this should be rare and self-clearing within the hour; a labelled
  estimate or the last good forecast shows meanwhile.
- **Missing panels** — a brief missing-inverters alert right after
  restart is suppressed until the first device list loads. Persistent
  missing panels usually mean an inverter or its communications path
  needs attention; check the Devices tab. Panels at 0 W at night is
  normal.

## Data & privacy

All runtime data stays in this folder and is git-ignored: `config.json`
(credentials and the PVS6 serial — file permissions 600), `history.jsonl`,
`alerts.jsonl`, `collector.log`, `sense_state.json`, `sense_audit.json`,
`forecast_history.json`, `forecast_cache.json`, `geocode_cache.json`
(the last two hold your ZIP's coordinates for the forecast). Config export/import excludes secrets. Backfill
credentials (Sense, SunStrong) live only in `config.json` on your machine
and are sent only to those services' own sign-in endpoints.

## Notes

- The Sense integration uses the unofficial community `sense_energy`
  library (read-only — Sense offers no official API). The SunStrong
  backfill likewise uses SunStrong's undocumented app API; endpoints may
  change, and sign-in can fail server-side even with correct credentials.
  Backfill is best-effort and never blocks live monitoring.
- PVS6 gateways can be fragile under repeated local API access. Polling
  is capped at a gentle cadence regardless of the Settings interval or an
  open tab, and the WebSocket stream can still go stale after several
  minutes on some units — the dashboard detects that, falls back to
  Sense solar when available, and reconnects under a bounded
  fast-reconnect cap (connect failures still back off gently) rather
  than hammering the gateway. Night rest keeps it untouched from
  sunset to sunrise.
- Grid sign: the PVS6 reports `net_p` positive when the grid is
  supplying the home (importing); the dashboard converts this at the
  boundary.
- Daily energy is computed from the PVS6 lifetime counters recorded by
  the collector, counted from the first reading of each day.
- Panels reading error / 0 W at night is normal.

## What's new

### v2.9.23–v2.9.25

**Enhancements**

- **Bounded 60-second fast reconnect** (v2.9.23) — when a healthy
  live stream goes stale (no message for 45 seconds), the dashboard
  reconnects after 60 seconds instead of waiting 15 minutes, capped
  at 12 fast reconnects per rolling hour before falling back to a
  15-minute retry. Enable/connect failures keep the gentle
  15/30/60-minute backoff, a stream healthy for over 30 minutes
  resets the counters, the gateway-offline alert floor is 10 minutes
  in stream mode (no alert spam per cycle), and each cycle is logged
  (connected time, frames, gap, attempt) so the experiment can be
  judged from the log. Sense solar covers the gaps, source-labelled.
- **Night rest, sunset to sunrise** (v2.9.24) — a PVS6-card setting,
  on by default: "If you're facing gateway issues, use this setting
  to prevent polling during night time (sunset to sunrise, based on
  your ZIP code). This doesn't impact Sense." Sunset/sunrise are
  computed from the forecast ZIP's coordinates and shown on the
  card; the gateway rests from 30 minutes after sunset until 30
  minutes before sunrise (no polling, streaming, device-list
  fetches, or offline alerts), Sense keeps home and grid live
  overnight, and contact resumes before sunrise with a backfill run.
  Without a forecast ZIP a fixed 6:00 PM–7:00 AM window is used.

**Bug fixes**

- **All line charts blank since v2.9.16** (v2.9.25) — `drawChart()`
  referenced a variable that only exists in the bar-chart code, so
  every line-chart draw threw a JavaScript `ReferenceError` after
  clearing the canvas and before painting axes: Overview Today,
  History production-vs-consumption, and Forecast hourly rendered
  completely empty (bar charts were unaffected; the data was fine).
  Fixed, plus sparse-data guards (null/NaN can't poison the scale,
  single points render, gaps over 2 hours break the line instead of
  sloping across missing hours) and backfilled points are labelled
  "(hourly avg)" in tooltips.

### v2.9.17–v2.9.22

**Enhancements**

- **Settings status cards** — the admin area is five cards (PVS6
  gateway, Sense, history backfill, solar forecast, Preferences) that
  show working/not-working status first and expand to their fields on
  demand. Each card saves independently with its own unsaved-changes
  flag; test and backfill buttons save their card first and say so.
  Conditional fields (credentials, MFA, SMTP, poll interval) appear
  only when relevant, and connection modes are plain-words choices
  ("Check every 15 minutes" vs "Live stream").
- **Forecast disk cache + fallback** — the last good Forecast.Solar
  result persists across restarts, stale data is labelled with its
  update time, and a labelled Open-Meteo radiation estimate covers
  today/tomorrow when Forecast.Solar is unavailable (estimates are
  never recorded into forecast-vs-actual grading).
- **Header icon buttons** — Gateway and Sense status are compact
  icon-plus-label buttons with status dot (offline gets a slash, so
  state is never colour alone), aligned with the theme toggle;
  clicking one opens Settings with that card expanded.

- **Documentation and help text** (v2.9.22) — every Settings card's
  help rewritten against current behaviour (per-card save, connection
  mode trade-offs, provisional backfill, forecast cache/fallback,
  alert delivery switches, header icons, grid in/out), stale section
  references fixed, and this README expanded with a settings guide
  and troubleshooting.

**Bug fixes**

- **Forecast rate-limit retry storm** — the forecast cache lived only
  in memory, so every restart refetched and every page load after a
  failure retried immediately, provoking Forecast.Solar HTTP 429s.
  The cache now persists on disk, failures back off (honouring
  Retry-After), and concurrent loads coalesce into one fetch.
- **Header pill stretch/alignment** — the tabs row forced the status
  pill columns to absorb its width, stretching the pills into wide
  blocks at a different height from the theme toggle. The header grid
  is fixed and all three controls share one height and baseline.

### v2.9.5–v2.9.16

**Enhancements**

- **WebSocket live stream mode** — Settings-selectable alternative to
  gentle polling: the PVS6's 1-second telemetry push stream with a
  30-second ping heartbeat, stale detection, gentle reconnect backoff,
  and Sense solar fallback while the gateway is unreachable.
- **Dual-meter instrument table** — PVS6 and Sense rows side by side
  (Solar / Home / Grid with capacity bars), each meter showing its own
  values regardless of the consumption-source setting. The Sense row
  appears only when Sense is enabled in Settings; stale Sense data is
  muted and labelled with its age.
- **Slim capacity bar** — replaces the capacity gauge disc: big
  percentage over a ticked 0–100% bar.
- **Header alignment** — title and live values left; top menu, Gateway /
  Sense status pills, and theme toggle right-aligned.
- **History backfill** — hourly gap filling from the SunStrong cloud
  (free-tier per-panel production; premium system data auto-detected)
  and Sense hourly history (consumption plus provisional production).
  Only empty hours are filled, records are source-labelled, re-runs are
  idempotent, Sense production is superseded by SunStrong values when
  they arrive, and a failure on one side never blocks the other.
- **Forecast-vs-actual gap labelling** — missing days render as
  "no data" instead of zero bars, partial days are marked partial, and
  the caption counts gap reasons truthfully with accuracy computed only
  over completed days.

**Bug fixes**

- **PVS6 grid sign was inverted** — `net_p` is positive when the grid is
  supplying the home (importing), not exporting. Grid direction, home
  derivation, and lifetime net import/export accounting are corrected.
  Note: history records stored earlier with the PVS6 as consumption
  source have the flipped grid sign; Sense-source records are
  unaffected.
- **Missing-inverters false alert on startup** — the alert no longer
  fires before the first device-list fetch after a restart (grace
  period until panels are seen once).
- **Forecast caption / zero actuals** — missing-forecast days were
  counted as predating forecast tracking, and days with no production
  records rendered as 0 kWh actuals. Both fixed (see gap labelling
  above).
- **Backfill login error reporting** — failures now name the transport
  used and include the server's sanitized error detail, and distinguish
  credential errors (400/401/403) from server-side rejections (5xx)
  instead of always blaming the password.
