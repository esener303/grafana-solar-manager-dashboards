#!/usr/bin/env python3
"""Run every panel query of the generated dashboards through Grafana's /api/ds/query and report errors/empty results.

usage: test_queries.py [from]   e.g. now-30d (default), now-1y
Uses GRAFANA_URL / GRAFANA_AUTH like build_dashboards.py. Exits 1 if any query errors or returns no rows.
"""
import base64
import glob
import json
import os
import sys
import urllib.error
import urllib.request

URL = os.environ.get("GRAFANA_URL", "http://localhost:3000")
AUTH = os.environ.get("GRAFANA_AUTH", "admin:admin")
DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboards")
# Query variables can't be resolved offline: substitute a subquery covering all values.
QUERY_VARS = {"device": "(SELECT device_id FROM devices)"}
H = {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(AUTH.encode()).decode()}


def variables(dash):
    """Variable values taken from the dashboard's own defaults, so they can't drift from build_dashboards.py."""
    out = {}
    for v in dash.get("templating", {}).get("list", []):
        name = v["name"]
        if name in QUERY_VARS:
            out[f"(${name})"] = QUERY_VARS[name]
        elif "current" in v:
            out[f"${{{name}}}"] = out[f"${name}"] = str(v["current"].get("value", ""))
    # longest first so $energy_summer isn't clobbered by a shorter $energy
    return dict(sorted(out.items(), key=lambda kv: -len(kv[0])))


files = sorted(glob.glob(os.path.join(DIR, "*.json")))
if not files:
    sys.exit(f"no dashboards in {DIR} - run build_dashboards.py first")

bad = total = 0
for f in files:
    with open(f) as fh:
        d = json.load(fh)
    subs = variables(d)
    for p in d["panels"]:
        for t in p.get("targets", []):
            sql = t["rawSql"]
            for k, v in subs.items():
                sql = sql.replace(k, v)
            body = {"from": sys.argv[1] if len(sys.argv) > 1 else "now-30d", "to": "now",
                    "queries": [dict(t, rawSql=sql, intervalMs=60000, maxDataPoints=1000)]}
            req = urllib.request.Request(URL + "/api/ds/query", json.dumps(body).encode(), H, method="POST")
            try:
                r = json.loads(urllib.request.urlopen(req).read())
            except urllib.error.HTTPError as e:
                r = json.loads(e.read() or b"{}")
            except urllib.error.URLError as e:
                sys.exit(f"cannot reach Grafana at {URL}: {e.reason}")
            res = r.get("results", {}).get(t["refId"], {})
            err = res.get("error") or r.get("message")
            rows = sum(len(fr["data"]["values"][0]) if fr.get("data", {}).get("values") else 0 for fr in res.get("frames", []))
            status = "ERR " if err else ("EMPTY" if rows == 0 else "ok  ")
            total += 1
            if err or rows == 0:
                bad += 1
            print(f"{status} {d['uid']:13} {p['title'][:48]:48} {t['refId']} rows={rows} {err or ''}")
print(f"{total} queries, problems: {bad}")
sys.exit(1 if bad else 0)
