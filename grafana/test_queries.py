"""Run every panel query of the generated dashboards through Grafana's /api/ds/query and report errors/empty results."""
import base64, glob, json, sys, urllib.request, urllib.error
URL, AUTH = "http://localhost:3000", "admin:admin"
VARS = {"$energy_summer": "0.117", "$energy_winter": "0.147", "$grid_fee": "0.072", "$levies": "0.0368", "$fixed_month": "9.00", "$vat": "1.081", "$price_feedin": "0.10",
        "($device)": "(SELECT device_id FROM devices)"}
H = {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(AUTH.encode()).decode()}
bad = 0
for f in sorted(glob.glob("dashboards/*.json")):
    d = json.load(open(f))
    for p in d["panels"]:
        for t in p.get("targets", []):
            sql = t["rawSql"]
            for k, v in VARS.items():
                sql = sql.replace(k, v)
            body = {"from": sys.argv[1] if len(sys.argv) > 1 else "now-30d", "to": "now",
                    "queries": [dict(t, rawSql=sql, intervalMs=60000, maxDataPoints=1000)]}
            req = urllib.request.Request(URL + "/api/ds/query", json.dumps(body).encode(), H, method="POST")
            try:
                r = json.loads(urllib.request.urlopen(req).read())
            except urllib.error.HTTPError as e:
                r = json.loads(e.read())
            res = r.get("results", {}).get(t["refId"], {})
            err = res.get("error") or r.get("message")
            rows = sum(len(fr["data"]["values"][0]) if fr.get("data", {}).get("values") else 0 for fr in res.get("frames", []))
            status = "ERR " if err else ("EMPTY" if rows == 0 else "ok  ")
            if err or rows == 0:
                bad += 1
            print(f"{status} {d['uid']:13} {p['title'][:48]:48} {t['refId']} rows={rows} {err or ''}")
print("problems:", bad)
