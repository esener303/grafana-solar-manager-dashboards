# Solar Manager → Grafana dashboards

Read-only integration of the [Solar Manager](https://www.solar-manager.ch) cloud API
(`https://cloud.solar-manager.ch`, header `X-API-Key`) into Grafana, with five ready-made dashboards.
Control endpoints (`PUT /v1/control/*`) are never called.

```
Solar Manager API ──► collector (Docker, Python) ──► TimescaleDB (Docker, 127.0.0.1:5433) ──► Grafana
```

## Dashboards (folder "Solar Manager")

| | |
|---|---|
| **☀️ Live** – current power, today's balance, live flow, PV vs forecast, devices | ![Live](docs/live.png) |
| **📊 Energy Analytics** – period KPIs, daily balance, autarky, monthly/yearly, heatmaps, profiles, load duration curve, records | ![Energy Analytics](docs/energy-analytics.png) |
| **☀️ PV & Forecast** – lifetime yield, 48 h forecast with band, day-ahead accuracy, YoY cumulative, production matrix, inverter curtailment | ![PV & Forecast](docs/pv-forecast.png) |
| **💰 Grid & Costs** – cost/revenue/savings with editable CHF tariff variables (summer/winter energy price, grid fee, levies, fixed charges, feed-in, VAT), quarterly/monthly bill, peak demand, meter counters | ![Grid & Costs](docs/grid-costs.png) |
| **🛰️ System & Devices** – gateway, data freshness/completeness, collector log, per-device power & connectivity | ![System & Devices](docs/system-devices.png) |

## What is collected

| Table | Source endpoint | Cadence | Notes |
|---|---|---|---|
| `live`, `live_device` | `/v3/users/{smId}/data/stream` | 10 s | compressed after 2 d, kept 90 d |
| `gw_data` | `/v3/users/{smId}/data/range?interval=300` | 5 min | backfilled from installation date |
| `device_data` | `/v3/devices/{id}/data/range?interval=300` | 5 min | per device incl. lifetime meter counters |
| `forecast` / `forecast_first` | `/v3/users/{smId}/data/forecast` | 15 min | latest + day-ahead snapshot (first value ≤ 24 h ahead, for accuracy) |
| `devices`, `gateway_status`, `overview` | `/v1/info/sensors`, `/v1/info/gateway`, `/v1/users`, `/v1/overview` | 30 min | |
| `gw_daily` | continuous aggregate of `gw_data` | 15 min | local-day (Europe/Zurich) rollup |

Three years of 5-min history take about 400 MB.

## Setup

Requirements: Docker, Python 3, a Grafana instance (11+), a Solar Manager API key.

```sh
cp .env.example .env                  # fill in SM_API_KEY, SM_ID, PG_PASSWORD
docker compose up -d --build          # start TimescaleDB + collector (backfills history on first start)
docker compose logs -f collector
```

`db/init.sql` and `db/functions.sql` are idempotent; the one-shot `migrate` service re-applies them on every
`docker compose up -d`, so schema changes also reach an existing database. The TimescaleDB image is pinned –
when bumping it, run `ALTER EXTENSION timescaledb UPDATE;` afterwards.

Add the Grafana datasource (uid **`solar-tsdb`**): either copy `grafana/provisioning/solar-datasource.yaml`
into Grafana's `provisioning/datasources/` and restart Grafana, or create a PostgreSQL datasource with
host `localhost:5433`, database `solar`, user/password `grafana`/`grafana` (read-only role, DB is bound
to 127.0.0.1 only – change the password in `db/init.sql` if you expose it), TimescaleDB enabled.

Then upload the dashboards:

```sh
python3 grafana/build_dashboards.py --push --url http://localhost:3000 --auth admin:admin   # or GRAFANA_URL / GRAFANA_AUTH
python3 grafana/test_queries.py                                                             # run every panel query through Grafana (exit 1 on errors/empty)
```

Pre-built JSON is also in `grafana/dashboards/` for manual import. Edit dashboards in
`grafana/build_dashboards.py`, not in the UI (a re-push overwrites UI changes).

### Tariff

The Grid & Costs dashboard defaults to an example Swiss single-rate tariff. Adjust the textbox variables at the
top of the dashboard (or the defaults in `cost_dashboard()` in `build_dashboards.py`) to your utility's prices.
If the Solar Manager grid meter measures a whole building (ZEV/EVG), costs are building-level.

## API limits & local API

- Cloud rate limit: 500 requests/h per endpoint (path without IDs), 1000/h for `/v3/users/{smId}/data/stream`,
  HTTP 429 when exceeded. The collector keeps a client-side budget at 90 % of those limits and honours the wait
  time returned with a 429. Normal operation uses ~360/h on the stream (10 s) and ≤ 24/h on everything else.
- Local API (gateway, no cloud): enable at web.solar-manager.ch → *Einstellungen* → *Local API* (HTTP or HTTPS,
  optional API key), then set `SM_LOCAL_URL=http://<gateway-ip>` (and `SM_LOCAL_KEY`) in `.env` and run
  `docker compose up -d`. Live data then comes from `/v2/point`, falling back to the cloud stream if the gateway
  is unreachable. 5-min history, forecast and device info always come from the cloud.

## Disclaimer

Unofficial project, not affiliated with Solar Manager AG. Use at your own risk.
