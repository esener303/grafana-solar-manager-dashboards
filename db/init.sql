CREATE EXTENSION IF NOT EXISTS timescaledb;

-- 5-minute gateway energy data (/v3/users/{smId}/data/range), backfilled from installation date.
-- *W = average power in W, *Wh = energy within the interval in Wh.
CREATE TABLE IF NOT EXISTS gw_data (
  t         timestamptz NOT NULL,
  sm_id     text        NOT NULL,
  p_w       double precision,  -- PV production power
  p_wh      double precision,  -- PV production energy
  c_w       double precision,  -- house consumption power
  c_wh      double precision,  -- house consumption energy
  i_wh      double precision,  -- grid import energy
  e_wh      double precision,  -- grid export (feed-in) energy
  sc_wh     double precision,  -- self-consumed PV energy
  c_pv_wh   double precision,  -- consumption covered by PV
  bc_w      double precision,  -- battery charge power
  bc_wh     double precision,
  bd_w      double precision,  -- battery discharge power
  bd_wh     double precision,
  soc       double precision,  -- battery state of charge (if any)
  c_other_w double precision,  -- consumption not attributed to a device
  fw        text,
  raw       jsonb,
  PRIMARY KEY (sm_id, t)
);
SELECT create_hypertable('gw_data', 't', if_not_exists => TRUE, chunk_time_interval => INTERVAL '30 days');

-- 5-minute per-device data (/v3/devices/{id}/data/range)
CREATE TABLE IF NOT EXISTS device_data (
  t              timestamptz NOT NULL,
  device_id      text        NOT NULL,
  power          double precision,
  i_wh           double precision,
  e_wh           double precision,
  i_wh_total     double precision,  -- lifetime meter (import / consumption)
  e_wh_total     double precision,  -- lifetime meter (export / production)
  signal         text,
  limit_type     int,
  target_percent double precision,
  soc            double precision,
  raw            jsonb,
  PRIMARY KEY (device_id, t)
);
SELECT create_hypertable('device_data', 't', if_not_exists => TRUE, chunk_time_interval => INTERVAL '30 days');

-- 10-second live stream (/v3/users/{smId}/data/stream)
CREATE TABLE IF NOT EXISTS live (
  t     timestamptz NOT NULL,
  sm_id text        NOT NULL,
  c_w   double precision,
  p_w   double precision,
  i_w   double precision,
  e_w   double precision,
  bc_w  double precision,
  bd_w  double precision,
  soc   double precision,
  raw   jsonb,
  PRIMARY KEY (sm_id, t)
);
SELECT create_hypertable('live', 't', if_not_exists => TRUE, chunk_time_interval => INTERVAL '1 day');

CREATE TABLE IF NOT EXISTS live_device (
  t          timestamptz NOT NULL,
  device_id  text        NOT NULL,
  power      double precision,
  signal     text,
  i_wh_total double precision,
  e_wh_total double precision,
  soc        double precision,
  PRIMARY KEY (device_id, t)
);
SELECT create_hypertable('live_device', 't', if_not_exists => TRUE, chunk_time_interval => INTERVAL '1 day');

-- PV forecast (15 min). Each slot keeps its most recent forecast, so past slots = forecast vs actual.
CREATE TABLE IF NOT EXISTS forecast (
  t          timestamptz PRIMARY KEY,
  p_w        double precision,
  p_w_min    double precision,
  p_w_max    double precision,
  fetched_at timestamptz NOT NULL DEFAULT now()
);
-- Day-ahead snapshot: forecast as first seen (issued the day before) for accuracy analysis
CREATE TABLE IF NOT EXISTS forecast_first (
  t          timestamptz PRIMARY KEY,
  p_w        double precision,
  p_w_min    double precision,
  p_w_max    double precision,
  fetched_at timestamptz NOT NULL DEFAULT now()
);

-- Device / sensor inventory
CREATE TABLE IF NOT EXISTS devices (
  device_id    text PRIMARY KEY,
  type         text,
  device_type  text,
  device_group text,
  tag          text,
  ip           text,
  mac          text,
  priority     int,
  signal       text,
  error_codes  jsonb,
  created_at   timestamptz,
  updated_at   timestamptz,
  raw          jsonb,
  seen_at      timestamptz NOT NULL DEFAULT now()
);

-- Gateway status snapshots
CREATE TABLE IF NOT EXISTS gateway_status (
  t               timestamptz NOT NULL DEFAULT now(),
  sm_id           text NOT NULL,
  signal          text,
  firmware        text,
  hardware        text,
  ip              text,
  last_error_date timestamptz,
  last_connection timestamptz,
  license         text,
  installer       text,
  tariff_type     text,
  device_count    int,
  raw             jsonb,
  PRIMARY KEY (sm_id, t)
);

-- Overview / statistics snapshots (/v1/overview)
CREATE TABLE IF NOT EXISTS overview (
  t   timestamptz PRIMARY KEY DEFAULT now(),
  raw jsonb
);

-- Collector heartbeat / errors
CREATE TABLE IF NOT EXISTS collector_log (
  t       timestamptz NOT NULL DEFAULT now(),
  level   text,
  source  text,
  message text
);

-- Live data is high-frequency: compress after 2 days, keep 90 days.
-- Guarded so this file can be re-applied (the migrate service runs it on every `docker compose up`):
-- changing compression settings fails once compressed chunks exist.
DO $$ BEGIN
  IF NOT (SELECT compression_enabled FROM timescaledb_information.hypertables WHERE hypertable_name = 'live') THEN
    ALTER TABLE live SET (timescaledb.compress, timescaledb.compress_segmentby = 'sm_id');
  END IF;
  IF NOT (SELECT compression_enabled FROM timescaledb_information.hypertables WHERE hypertable_name = 'live_device') THEN
    ALTER TABLE live_device SET (timescaledb.compress, timescaledb.compress_segmentby = 'device_id');
  END IF;
END $$;
SELECT add_compression_policy('live', INTERVAL '2 days', if_not_exists => TRUE);
SELECT add_compression_policy('live_device', INTERVAL '2 days', if_not_exists => TRUE);
SELECT add_retention_policy('live', INTERVAL '90 days', if_not_exists => TRUE);
SELECT add_retention_policy('live_device', INTERVAL '90 days', if_not_exists => TRUE);

-- Convenience view: device names joined to data
CREATE OR REPLACE VIEW device_data_named AS
SELECT d.*, coalesce(nullif(v.tag,''), v.device_group || ' (' || v.device_type || ')') AS device_name, v.device_type
FROM device_data d LEFT JOIN devices v USING (device_id);

-- Daily rollup (local time) used by most analytics panels
CREATE MATERIALIZED VIEW IF NOT EXISTS gw_daily
WITH (timescaledb.continuous) AS
SELECT time_bucket('1 day', t, 'Europe/Zurich') AS day,
       sm_id,
       sum(p_wh)/1000  AS prod_kwh,
       sum(c_wh)/1000  AS cons_kwh,
       sum(i_wh)/1000  AS import_kwh,
       sum(e_wh)/1000  AS export_kwh,
       sum(sc_wh)/1000 AS selfcons_kwh,
       sum(bc_wh)/1000 AS batt_charge_kwh,
       sum(bd_wh)/1000 AS batt_discharge_kwh,
       max(p_w)        AS peak_prod_w,
       max(c_w)        AS peak_cons_w,
       min(c_w)        AS min_cons_w,
       count(*)        AS samples
FROM gw_data
GROUP BY 1, 2
WITH NO DATA;
SELECT add_continuous_aggregate_policy('gw_daily',
  start_offset => INTERVAL '40 days', end_offset => INTERVAL '5 minutes',
  schedule_interval => INTERVAL '15 minutes', if_not_exists => TRUE);
ALTER MATERIALIZED VIEW gw_daily SET (timescaledb.materialized_only = false);

-- Grafana read-only user
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grafana') THEN
    CREATE ROLE grafana LOGIN PASSWORD 'grafana';
  END IF;
END $$;
GRANT USAGE ON SCHEMA public TO grafana;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO grafana;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO grafana;
