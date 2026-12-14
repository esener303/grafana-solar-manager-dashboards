"""Solar Manager -> TimescaleDB collector (read-only; never calls control endpoints)."""
import json
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import psycopg
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

API = os.environ.get("SM_API_BASE", "https://cloud.solar-manager.ch")
KEY = os.environ["SM_API_KEY"]
SM_ID = os.environ["SM_ID"]
DSN = os.environ["PG_DSN"]
LIVE_EVERY = int(os.environ.get("LIVE_INTERVAL", "10"))
RANGE_EVERY = int(os.environ.get("RANGE_INTERVAL", "300"))
FORECAST_EVERY = int(os.environ.get("FORECAST_INTERVAL", "900"))
INFO_EVERY = int(os.environ.get("INFO_INTERVAL", "1800"))
BACKFILL_PAUSE = float(os.environ.get("BACKFILL_PAUSE", "1.0"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(levelname)s %(message)s")
log = logging.getLogger("collector")
session = requests.Session()
session.headers.update({"X-API-Key": KEY, "Accept": "application/json", "User-Agent": "solar-grafana-collector"})


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


class RateLimiter:
    """Client-side budget mirroring the cloud limits: per endpoint (path without IDs) per rolling hour.
    Docs: 500/h default, 1000/h for /v3/users/{smId}/data/stream. We keep a 10 % safety margin."""
    LIMITS = {"/v3/users/{id}/data/stream": 1000}
    DEFAULT = 500
    MARGIN = 0.9

    def __init__(self):
        self.calls = {}
        self.lock = threading.Lock()

    @staticmethod
    def key(path):
        return re.sub(r"/[0-9A-Fa-f]{16,24}(?=/|$)", "/{id}", path)

    def acquire(self, path):
        k = self.key(path)
        limit = int(self.LIMITS.get(k, self.DEFAULT) * self.MARGIN)
        while True:
            with self.lock:
                q = self.calls.setdefault(k, deque())
                now = time.monotonic()
                while q and now - q[0] >= 3600:
                    q.popleft()
                if len(q) < limit:
                    q.append(now)
                    return
                wait = 3600 - (now - q[0]) + 1
            log.warning("rate budget for %s exhausted (%d/h), waiting %.0fs", k, limit, wait)
            time.sleep(min(wait, 300))


limiter = RateLimiter()


def retry_after(r, default):
    """429 responses state how long to wait: honour Retry-After header or a number of seconds in the message."""
    h = r.headers.get("Retry-After")
    if h and h.isdigit():
        return int(h) + 1
    m = re.search(r"(\d+)\s*(?:s|sec|seconds|Sekunden)", r.text or "")
    return int(m.group(1)) + 1 if m else default


def api(path, params=None, retries=5):
    for attempt in range(retries):
        limiter.acquire(path)
        try:
            r = session.get(API + path, params=params, timeout=90)
            if r.status_code == 429:
                wait = min(retry_after(r, 60 * 2 ** attempt), 3600)
                log.warning("%s -> 429 rate limited (%s), waiting %ss", path, r.text[:200], wait)
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                wait = 5 * 2 ** attempt
                log.warning("%s -> %s, retry in %ss", path, r.status_code, wait)
                time.sleep(wait)
                continue
            if r.status_code in (401, 403):
                raise RuntimeError(f"{path} -> {r.status_code}: API key invalid, expired or missing 'read' scope")
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            if attempt == retries - 1:
                raise
            log.warning("%s failed (%s), retrying", path, e)
            time.sleep(5 * 2 ** attempt)
    raise RuntimeError(f"giving up on {path}")


# ---------------------------------------------------------------- optional local gateway API
LOCAL_URL = os.environ.get("SM_LOCAL_URL", "").rstrip("/")   # e.g. http://<gateway-ip>
LOCAL_KEY = os.environ.get("SM_LOCAL_KEY", "")
local_session = requests.Session()
local_session.verify = False  # gateway uses a self-signed certificate for https
if LOCAL_KEY:
    local_session.headers["X-API-Key"] = LOCAL_KEY


def local_point():
    r = local_session.get(LOCAL_URL + "/v2/point", timeout=5)
    r.raise_for_status()
    return r.json()


def db():
    return psycopg.connect(DSN, autocommit=True)


def dblog(conn, level, source, msg):
    try:
        conn.execute("INSERT INTO collector_log(level, source, message) VALUES (%s,%s,%s)", (level, source, str(msg)[:2000]))
    except Exception:  # noqa: BLE001
        pass


def g(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


# ---------------------------------------------------------------- writers
GW_SQL = """
INSERT INTO gw_data (t, sm_id, p_w, p_wh, c_w, c_wh, i_wh, e_wh, sc_wh, c_pv_wh, bc_w, bc_wh, bd_w, bd_wh, soc, c_other_w, fw, raw)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (sm_id, t) DO UPDATE SET p_w=EXCLUDED.p_w, p_wh=EXCLUDED.p_wh, c_w=EXCLUDED.c_w, c_wh=EXCLUDED.c_wh,
  i_wh=EXCLUDED.i_wh, e_wh=EXCLUDED.e_wh, sc_wh=EXCLUDED.sc_wh, c_pv_wh=EXCLUDED.c_pv_wh, bc_w=EXCLUDED.bc_w,
  bc_wh=EXCLUDED.bc_wh, bd_w=EXCLUDED.bd_w, bd_wh=EXCLUDED.bd_wh, soc=EXCLUDED.soc, c_other_w=EXCLUDED.c_other_w,
  fw=EXCLUDED.fw, raw=EXCLUDED.raw
"""

DEV_SQL = """
INSERT INTO device_data (t, device_id, power, i_wh, e_wh, i_wh_total, e_wh_total, signal, limit_type, target_percent, soc, raw)
VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
ON CONFLICT (device_id, t) DO UPDATE SET power=EXCLUDED.power, i_wh=EXCLUDED.i_wh, e_wh=EXCLUDED.e_wh,
  i_wh_total=EXCLUDED.i_wh_total, e_wh_total=EXCLUDED.e_wh_total, signal=EXCLUDED.signal,
  limit_type=EXCLUDED.limit_type, target_percent=EXCLUDED.target_percent, soc=EXCLUDED.soc, raw=EXCLUDED.raw
"""


def meter(v):
    return None if v is None or v < 0 else v  # API uses -1 for "not available"


def write_gw(conn, rows):
    with conn.cursor() as cur:
        cur.executemany(GW_SQL, [(
            ts(r["t"]), SM_ID, g(r, "pW"), g(r, "pWh"), g(r, "cW"), g(r, "cWh"), g(r, "iWh"), g(r, "eWh"),
            g(r, "scWh"), g(r, "cPvWh"), g(r, "bcW"), g(r, "bcWh"), g(r, "bdW"), g(r, "bdWh"),
            g(r, "soc", "SOC", "batterySoc"), g(r, "cOtherW"), g(r, "fw"), json.dumps(r)) for r in rows])
    return len(rows)


def write_dev(conn, device_id, rows):
    with conn.cursor() as cur:
        cur.executemany(DEV_SQL, [(
            ts(r["t"]), device_id, g(r, "power"), g(r, "iWh"), g(r, "eWh"), meter(g(r, "iWhTotal")),
            meter(g(r, "eWhTotal")), g(r, "signal"), g(r, "limitType"), g(r, "targetPercent"),
            g(r, "soc", "SOC"), json.dumps(r)) for r in rows])
    return len(rows)


# ---------------------------------------------------------------- jobs
def device_ids(conn):
    return [r[0] for r in conn.execute("SELECT device_id FROM devices ORDER BY device_id").fetchall()]


def norm_type(t):
    """v3 device types are e.g. 'smartmeter', 'carCharger'; normalise to the kebab-case used by v1 ('smart-meter')."""
    t = re.sub(r"(?<!^)(?=[A-Z])", "-", t or "").lower()
    return {"smartmeter": "smart-meter"}.get(t, t)


def job_info(conn):
    # v3 inventory (v1 /info/sensors is deprecated 2026-05, removed 2027-05); connectivity comes from the stream
    stream = {d["_id"]: d for d in api(f"/v3/users/{SM_ID}/data/stream").get("devices", [])}
    try:
        sensors = [dict(s, device_type=norm_type(s.get("type")), device_group=s.get("deviceKey"),
                        signal=stream.get(s["_id"], {}).get("signal"), errorCodes=s.get("errorCodes", []))
                   for s in api(f"/v3/users/{SM_ID}/devices")]
    except Exception:  # noqa: BLE001  - fall back to the deprecated v1 endpoint while it still exists
        log.warning("v3 devices failed, falling back to /v1/info/sensors", exc_info=True)
        sensors = api(f"/v1/info/sensors/{SM_ID}")
    with conn.cursor() as cur:
        for s in sensors:
            cur.execute("""
              INSERT INTO devices (device_id, type, device_type, device_group, tag, ip, mac, priority, signal, error_codes,
                                   created_at, updated_at, raw, seen_at)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now())
              ON CONFLICT (device_id) DO UPDATE SET type=EXCLUDED.type, device_type=EXCLUDED.device_type,
                device_group=EXCLUDED.device_group, tag=EXCLUDED.tag, ip=EXCLUDED.ip, mac=EXCLUDED.mac,
                priority=EXCLUDED.priority, signal=EXCLUDED.signal, error_codes=EXCLUDED.error_codes,
                created_at=EXCLUDED.created_at, updated_at=EXCLUDED.updated_at, raw=EXCLUDED.raw, seen_at=now()""",
                (s["_id"], s["device_type"].replace("-", " ").title(), s.get("device_type"), s.get("device_group"),
                 (s.get("tag") or {}).get("name") if isinstance(s.get("tag"), dict) else s.get("tag"),
                 s.get("ip"), s.get("mac"), s.get("priority"), s.get("signal"), json.dumps(s.get("errorCodes", [])),
                 ts(s.get("createdAt")), ts(s.get("updatedAt")), json.dumps(s)))
    users = api("/v1/users")
    u = next((x for x in users if x.get("sm_id") == SM_ID), users[0] if users else {})
    gw = api(f"/v1/info/gateway/{SM_ID}").get("gateway", {})
    conn.execute("""INSERT INTO gateway_status (sm_id, signal, firmware, hardware, ip, last_error_date, last_connection,
                    license, installer, tariff_type, device_count, raw) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                 (SM_ID, gw.get("signal") or u.get("signal"), gw.get("firmware"), u.get("hardware_version"), gw.get("ip"),
                  ts(gw.get("lastErrorDate")), ts(u.get("last_connection")), u.get("license"), u.get("installer"),
                  u.get("tariffType"), u.get("device_count"), json.dumps({"gateway": gw})))
    conn.execute("INSERT INTO overview (raw) VALUES (%s) ON CONFLICT DO NOTHING", (json.dumps(api("/v1/overview")),))
    log.info("info: %d devices, gateway %s", len(sensors), gw.get("signal"))
    return ts(u.get("registration_date"))


live_state = {"source": None}


def grid_split(s):
    """Grid import/export power. Cloud stream has iW/eW; the local /v2/point only has Wh, so use the power balance
    grid = consumption - production + battery charge - battery discharge."""
    if s.get("iW") is not None or s.get("eW") is not None:
        return s.get("iW"), s.get("eW")
    grid = (s.get("cW") or 0) - (s.get("pW") or 0) + (s.get("bcW") or 0) - (s.get("bdW") or 0)
    return max(grid, 0), max(-grid, 0)


def job_live(conn):
    s, source = None, "cloud"
    if LOCAL_URL:
        try:
            s, source = local_point(), "local"
        except Exception as e:  # noqa: BLE001
            if live_state["source"] != "cloud":
                log.warning("local API unavailable (%s) - falling back to cloud stream", e)
                dblog(conn, "warning", "live", f"local API unavailable, using cloud: {e}")
    if s is None:
        s = api(f"/v3/users/{SM_ID}/data/stream")
    if live_state["source"] != source:
        log.info("live source: %s", source)
        live_state["source"] = source
    t = ts(s["t"])
    i_w, e_w = grid_split(s)
    conn.execute("""INSERT INTO live (t, sm_id, c_w, p_w, i_w, e_w, bc_w, bd_w, soc, raw)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                 (t, SM_ID, s.get("cW"), s.get("pW"), i_w, e_w, s.get("bcW"), s.get("bdW"),
                  g(s, "soc", "SOC"), json.dumps(dict(s, src=source))))
    with conn.cursor() as cur:
        for d in s.get("devices", []):
            cur.execute("""INSERT INTO live_device (t, device_id, power, signal, i_wh_total, e_wh_total, soc)
                           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (t, d["_id"], d.get("power"), d.get("signal"), meter(d.get("iWhTotal")),
                         meter(d.get("eWhTotal")), g(d, "soc", "SOC")))


def job_forecast(conn):
    data = api(f"/v3/users/{SM_ID}/data/forecast").get("data", [])
    with conn.cursor() as cur:
        for f in data:
            vals = (ts(f["t"]), f.get("pW"), f.get("pWmin"), f.get("pWmax"))
            cur.execute("""INSERT INTO forecast (t, p_w, p_w_min, p_w_max, fetched_at) VALUES (%s,%s,%s,%s,now())
                           ON CONFLICT (t) DO UPDATE SET p_w=EXCLUDED.p_w, p_w_min=EXCLUDED.p_w_min,
                           p_w_max=EXCLUDED.p_w_max, fetched_at=now()""", vals)
            # day-ahead snapshot: the forecast covers ~48 h, so a slot is first seen ~48 h ahead. Only snapshot it once
            # it is within 24 h, so the first stored value is the forecast issued ~24 h before (not ~48 h before).
            if timedelta(hours=12) <= vals[0] - utcnow() <= timedelta(hours=24):
                cur.execute("""INSERT INTO forecast_first (t, p_w, p_w_min, p_w_max) VALUES (%s,%s,%s,%s)
                               ON CONFLICT (t) DO NOTHING""", vals)
    log.info("forecast: %d slots", len(data))


def last_t(conn, table, col, key):
    r = conn.execute(f"SELECT max(t) FROM {table} WHERE {col}=%s", (key,)).fetchone()
    return r[0]


def sync_range(conn, start, end, chunk_days, fetch, write, label):
    cur = start
    total = 0
    while cur < end:
        nxt = min(cur + timedelta(days=chunk_days), end)
        rows = fetch(cur, nxt)
        total += write(rows) if rows else 0
        cur = nxt
        if (end - start) > timedelta(days=1):
            time.sleep(BACKFILL_PAUSE)
    if total:
        log.info("%s: %d rows %s -> %s", label, total, start.date(), end.date())
    return total


def job_range(conn, since_default):
    end = utcnow()
    # gateway
    lt = last_t(conn, "gw_data", "sm_id", SM_ID)
    start = (lt - timedelta(minutes=30)) if lt else since_default
    sync_range(conn, start, end, 30,
               lambda a, b: api(f"/v3/users/{SM_ID}/data/range",
                                {"from": iso(a), "to": iso(b), "interval": 300}).get("data", []),
               lambda rows: write_gw(conn, rows), "gateway")
    if start < end - timedelta(days=30):
        # backfilled data older than the aggregate policy window must be materialised explicitly,
        # otherwise gw_daily (real-time aggregation only above the watermark) would not show it
        conn.execute("CALL refresh_continuous_aggregate('gw_daily', %s, %s)", (start, end - timedelta(hours=1)))
        log.info("gw_daily refreshed for %s -> %s", start.date(), end.date())
    # devices
    for dev in device_ids(conn):
        lt = last_t(conn, "device_data", "device_id", dev)
        start = (lt - timedelta(minutes=30)) if lt else since_default
        sync_range(conn, start, end, 7,
                   lambda a, b, dev=dev: api(f"/v3/devices/{dev}/data/range",
                                             {"from": iso(a), "to": iso(b), "interval": 300}).get("data", []),
                   lambda rows, dev=dev: write_dev(conn, dev, rows), f"device {dev}")


# ---------------------------------------------------------------- scheduler
def loop(name, every, fn, initial_delay=0):
    def run():
        time.sleep(initial_delay)
        conn = None
        while True:
            t0 = time.monotonic()
            try:
                if conn is None or conn.closed:
                    conn = db()
                fn(conn)
            except Exception as e:  # noqa: BLE001
                log.exception("%s failed", name)
                try:
                    dblog(conn, "error", name, e)
                except Exception:  # noqa: BLE001
                    conn = None
            time.sleep(max(1, every - (time.monotonic() - t0)))
    th = threading.Thread(target=run, name=name, daemon=True)
    th.start()
    return th


def main():
    for i in range(30):
        try:
            conn = db()
            break
        except psycopg.OperationalError:
            log.info("waiting for database...")
            time.sleep(2)
    else:
        raise SystemExit("database unavailable")
    reg = job_info(conn)
    since = os.environ.get("BACKFILL_FROM")
    since = ts(since) if since else (reg or utcnow() - timedelta(days=365)).replace(hour=0, minute=0, second=0, microsecond=0)
    log.info("backfill start: %s", since)
    dblog(conn, "info", "main", f"collector started, backfill from {since}")
    conn.close()

    loop("live", LIVE_EVERY, job_live)
    loop("forecast", FORECAST_EVERY, job_forecast)
    loop("info", INFO_EVERY, job_info, initial_delay=INFO_EVERY)
    loop("range", RANGE_EVERY, lambda c: job_range(c, since))
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
