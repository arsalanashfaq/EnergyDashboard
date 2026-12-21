# Energy Dashboard

A local-first home energy dashboard for a SunPower PVS6 solar gateway and a
Sense home energy monitor. It runs entirely on your own machine (Python 3
standard library only), polls the PVS6 over your LAN, optionally merges live
Sense data, and stores all history locally — no cloud, no account.

![version](https://img.shields.io/badge/version-2.9.4-blue)

## Features

- **Overview** — live solar / home / grid with source-labelled values
  (PVS6 vs Sense), energy-flow visual with seasonal backgrounds, capacity
  gauge, production vs consumption chart (day / hour / minute windows),
  solar forecast strip
- **Live** — current values, gateway status + latency, per-panel watts,
  gateway connectivity test
- **History** — day / week / month / year views, daily totals and peaks,
  a production-vs-consumption chart with checkboxes to show either series
  or both, CSV export. Import/export totals skip record gaps over
  30 minutes, so a gateway outage doesn't invent phantom grid energy
- **Devices** — per-inverter status, contribution and semicircular gauges,
  underperforming / stale / missing-inverter detection
- **Gentle gateway polling** — PVS6 livedata at most every 15 minutes and
  the full device list at most hourly, with 15/30/60-minute failure backoff
  and no repeated logins, so a fragile gateway web server is touched as
  little as possible. If the gateway is down and Sense is configured, live
  solar falls back to Sense (source-labelled); panel data stays last-known
- **Sense** — live device list, appliance costs (day / week / month / billing
  cycle), Always On and Other breakdown, today-by-hour bars, power-quality
  log, and a **Sense audit** that reviews Sense's detected devices: draw
  signature guesses, generic-name / ghost / duplicate / merge-candidate /
  implausible-label flags, a Sense-app fix-it checklist, and a live
  identification test (Sense's API is read-only, so fixes happen in the
  Sense app; corrected labels are kept locally)
- **Forecast** — forecast-vs-actual comparison for the last 10 days,
  Forecast.Solar estimate for today/tomorrow, Open-Meteo based week/month
  estimates
- **Alerts** — gateway offline, low production, inverter issues, Sense
  appliance finished / long-running; banner, email (SMTP) and webhook
  (incl. Home Assistant)
- **Settings** — collapsible sections for connection, Sense (data mode:
  live stream or polling; consumption source: Sense or PVS6), forecast,
  dashboard tab order, alerts and notifications, config export/import
  (secrets excluded)

Accessible on the LAN (binds 0.0.0.0, no login) — designed for a home
network only.

## Quick start

```bash
git clone <this-repo>
cd energy-dashboard
python3 server.py
```

Then open http://127.0.0.1:8765 and complete the setup card with your
PVS6's LAN IP and serial number. On macOS you can instead double-click
`start.command`. In Settings → Connection, also enter your expected panel
count, your panels' wattage, and (optionally) your system size in kW —
the gauges, panel percentages, and forecast are all driven by those
values; nothing about anyone's array is baked into the code. Add your
ZIP, roof tilt, and panel direction in Settings → Solar forecast, and
your utility's rate in Settings → Billing & costs.

For the Sense integration, install the optional dependencies and enter
your Sense credentials in Settings:

```bash
pip3 install --user -r requirements.txt
```

## Data & privacy

All runtime data stays in this folder and is git-ignored: `config.json`
(credentials and the PVS6 serial — file permissions 600), `history.jsonl`,
`alerts.jsonl`, `collector.log`, `sense_state.json`, `sense_audit.json`,
`forecast_history.json`. Config export/import excludes secrets.

## Notes

- The Sense integration uses the unofficial community `sense_energy`
  library (read-only — Sense offers no official API).
- Daily energy is computed from the PVS6 lifetime counters recorded by
  the collector, counted from the first reading of each day.
- Panels reading error / 0 W at night is normal.
- PVS6 polling is capped at a gentle cadence (livedata every 15 minutes,
  device list hourly) regardless of the Settings interval or an open tab;
  a slower Settings interval still wins. Solar/panel numbers can therefore
  be up to 15 minutes / an hour old, while Sense home usage still streams
  live. When the gateway is unreachable and Sense is configured, the live
  solar reading comes from Sense until the PVS6 answers again.
