#!/usr/bin/env python3
"""Generate Solar Manager Grafana dashboards and (optionally) push them to Grafana.

usage: build_dashboards.py [--push] [--url http://localhost:3000] [--auth admin:admin]
"""
import argparse
import base64
import json
import os
import urllib.error
import urllib.request
from datetime import date

DS = {"type": "grafana-postgresql-datasource", "uid": "solar-tsdb"}
TZ = "Europe/Zurich"
FOLDER_UID = "solar-manager"
OUT = os.path.join(os.path.dirname(__file__), "dashboards")
YEARS = list(range(2023, date.today().year + 1))

# Fixed colour per energy flow (validated dark-mode categorical order; see README)
C = {
    "cons": "#338ced",     # consumption   - blue
    "import": "#e76624",   # grid import   - orange
    "export": "#00a888",   # feed-in       - aqua
    "pv": "#d28e05",       # PV production - yellow
    "self": "#e24d8b",     # self-consumed - magenta
    "batt": "#0aac23",     # battery       - green
    "fc": "#9887ef",       # forecast      - violet
}
YEAR_COLORS = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"]
SEQ = "Blues"  # sequential scheme for heatmaps
STATUS = {"good": "#0aac23", "warn": "#d28e05", "bad": "#eb6263"}

LOCAL = f"(t AT TIME ZONE '{TZ}')"


# ------------------------------------------------------------------ helpers
class Layout:
    def __init__(self):
        self.y = 0
        self.x = 0
        self.row_h = 0
        self.pid = 0
        self.panels = []

    def add(self, panel, w, h):
        if self.x + w > 24:
            self.newline()
        self.pid += 1
        panel["id"] = self.pid
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        self.panels.append(panel)
        return panel

    def newline(self):
        if self.x:
            self.y += self.row_h
        self.x, self.row_h = 0, 0

    def row(self, title, collapsed=False):
        self.newline()
        self.pid += 1
        self.panels.append({"type": "row", "title": title, "id": self.pid, "collapsed": collapsed,
                            "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": []})
        self.y += 1


def tgt(sql, fmt="table", ref="A"):
    return {"refId": ref, "datasource": DS, "rawQuery": True, "editorMode": "code", "format": fmt, "rawSql": sql.strip()}


def color_overrides(mapping):
    """mapping: series name -> hex"""
    return [{"matcher": {"id": "byName", "options": name},
             "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": col}}]}
            for name, col in mapping.items()]


def base(ptype, title, targets, desc="", unit=None, decimals=None, overrides=None, options=None, custom=None,
         color=None, thresholds=None, minv=None, maxv=None, mappings=None, links=None, transformations=None):
    defaults = {"custom": custom or {}}
    if unit:
        defaults["unit"] = unit
    if decimals is not None:
        defaults["decimals"] = decimals
    if color:
        defaults["color"] = color
    if thresholds:
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
    if minv is not None:
        defaults["min"] = minv
    if maxv is not None:
        defaults["max"] = maxv
    if mappings:
        defaults["mappings"] = mappings
    p = {"type": ptype, "title": title, "description": desc, "datasource": DS,
         "targets": targets if isinstance(targets, list) else [targets],
         "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
         "options": options or {}}
    if links:
        p["links"] = links
    if transformations:
        p["transformations"] = transformations
    return p


def stat(title, sql, unit, col=None, desc="", decimals=1, thresholds=None, graph=False, fmt="table", text_mode="value",
         mappings=None):
    color = {"mode": "fixed", "fixedColor": col} if col else {"mode": "thresholds"}
    return base("stat", title, tgt(sql, fmt), desc, unit, decimals, color=color,
                thresholds=thresholds or [{"color": "text", "value": None}], mappings=mappings,
                options={"reduceOptions": {"calcs": ["lastNotNull"], "fields": "" if unit else "/.*/", "values": False},
                         "colorMode": "value" if col or thresholds or mappings else "none", "graphMode": "area" if graph else "none",
                         "textMode": text_mode, "justifyMode": "center", "wideLayout": True,
                         "showPercentChange": False})


def timeseries(title, sqls, unit, colors, desc="", stack=False, bars=False, fill=10, decimals=None, negative=None,
               dashed=None, band=None, line_interp="smooth", minv=None, legend_calcs=None, max_points=None):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 2, "fillOpacity": 80 if bars else fill,
              "gradientMode": "none" if bars else "opacity", "showPoints": "never", "lineInterpolation": line_interp,
              "spanNulls": 900000, "stacking": {"mode": "normal" if stack else "none", "group": "A"},
              "axisSoftMin": 0, "barAlignment": 0, "axisBorderShow": False,
              "thresholdsStyle": {"mode": "off"}}
    ov = color_overrides(colors)
    for name in negative or []:
        ov.append({"matcher": {"id": "byName", "options": name},
                   "properties": [{"id": "custom.transform", "value": "negative-Y"}]})
    for name in dashed or []:
        ov.append({"matcher": {"id": "byName", "options": name},
                   "properties": [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}},
                                  {"id": "custom.fillOpacity", "value": 0}]})
    if band:  # (lower, upper, color)
        lo, hi, col = band
        ov.append({"matcher": {"id": "byName", "options": hi},
                   "properties": [{"id": "custom.fillBelowTo", "value": lo}, {"id": "custom.lineWidth", "value": 0},
                                  {"id": "custom.fillOpacity", "value": 18}, {"id": "custom.hideFrom",
                                  "value": {"legend": True, "tooltip": False, "viz": False}},
                                  {"id": "color", "value": {"mode": "fixed", "fixedColor": col}}]})
        ov.append({"matcher": {"id": "byName", "options": lo},
                   "properties": [{"id": "custom.lineWidth", "value": 0}, {"id": "custom.fillOpacity", "value": 0},
                                  {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}},
                                  {"id": "color", "value": {"mode": "fixed", "fixedColor": col}}]})
    targets = [tgt(s, "time_series", chr(65 + i)) for i, s in enumerate(sqls if isinstance(sqls, list) else [sqls])]
    p = base("timeseries", title, targets, desc, unit, decimals, overrides=ov, custom=custom, minv=minv,
             color={"mode": "palette-classic"},
             options={"legend": {"displayMode": "table" if legend_calcs else "list", "placement": "bottom",
                                 "showLegend": True, "calcs": legend_calcs or []},
                      "tooltip": {"mode": "multi", "sort": "none"}})
    if max_points:
        p["maxDataPoints"] = max_points
    return p


def barchart(title, sql, unit, colors, desc="", stack=False, decimals=1, xfield=None, horizontal=False,
             label_rotation=0, show_values="never"):
    custom = {"lineWidth": 0, "fillOpacity": 85, "gradientMode": "none", "axisSoftMin": 0, "axisBorderShow": False}
    return base("barchart", title, tgt(sql), desc, unit, decimals, overrides=color_overrides(colors), custom=custom,
                color={"mode": "palette-classic"},
                options={"orientation": "horizontal" if horizontal else "auto", "barWidth": 0.82, "groupWidth": 0.75,
                         "stacking": "normal" if stack else "none", "showValue": show_values,
                         "xTickLabelRotation": label_rotation, "xTickLabelSpacing": 0, "xField": xfield,
                         "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                         "tooltip": {"mode": "multi", "sort": "none"}, "fullHighlight": False})


def table(title, sql, desc="", overrides=None, sort=None, unit=None, decimals=None, footer=False):
    opts = {"showHeader": True, "cellHeight": "sm", "footer": {"show": footer, "reducer": ["sum"], "countRows": False}}
    if sort:
        opts["sortBy"] = [{"displayName": sort[0], "desc": sort[1]}]
    return base("table", title, tgt(sql), desc, unit, decimals, overrides=overrides,
                custom={"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False}, options=opts)


def heatmap(title, sql, unit, desc="", scheme=SEQ, ylabel="Hour of day"):
    return base("heatmap", title, tgt(sql, "time_series"), desc, unit, None,
                custom={"hideFrom": {"legend": False, "tooltip": False, "viz": False}, "scaleDistribution": {"type": "linear"}},
                options={"calculate": False, "cellGap": 1, "rowsFrame": {"layout": "le"},
                         "color": {"mode": "scheme", "scheme": scheme, "steps": 64, "reverse": False, "exponent": 0.5,
                                   "fill": "dark-orange", "scale": "exponential"},
                         "yAxis": {"axisPlacement": "left", "axisLabel": ylabel, "unit": "", "reverse": False},
                         "cellValues": {"unit": unit, "decimals": 2},
                         "tooltip": {"mode": "single", "yHistogram": False, "showColorScale": True},
                         "legend": {"show": True}, "exemplars": {"color": "rgba(255,0,255,0.7)"},
                         "filterValues": {"le": 1e-9}, "showValue": "never"})


def text(title, content):
    return {"type": "text", "title": title, "options": {"mode": "markdown", "content": content},
            "fieldConfig": {"defaults": {}, "overrides": []}}


def pct_thresholds():
    return [{"color": STATUS["bad"], "value": None}, {"color": STATUS["warn"], "value": 30},
            {"color": STATUS["good"], "value": 60}]


def dashboard(uid, title, layout, tags, time_from="now-24h", refresh="", variables=None, desc="", links=True, time_to="now"):
    return {
        "uid": uid, "title": title, "description": desc, "tags": ["solar", "solar-manager"] + tags,
        "timezone": "browser", "editable": True, "graphTooltip": 1, "schemaVersion": 41,
        "time": {"from": time_from, "to": time_to}, "refresh": refresh,
        "fiscalYearStartMonth": 0, "weekStart": "monday",
        "templating": {"list": variables or []},
        "annotations": {"list": [{"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
                                  "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
                                  "name": "Annotations & Alerts", "type": "dashboard"}]},
        "links": [{"title": "Solar dashboards", "type": "dashboards", "tags": ["solar-manager"], "asDropdown": True,
                   "includeVars": False, "keepTime": True, "icon": "external link"},
                  {"title": "Solar Manager web", "type": "link", "url": "https://web.solar-manager.ch/overview",
                   "targetBlank": True, "icon": "external link"}] if links else [],
        "panels": layout.panels,
    }


def textbox(name, label, default, desc=""):
    return {"type": "textbox", "name": name, "label": label, "query": default, "current": {"text": default, "value": default},
            "options": [{"selected": True, "text": default, "value": default}], "hide": 0, "description": desc}


# Reusable SQL snippets ----------------------------------------------------
TODAY = f"t >= date_trunc('day', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}'"
DAY = f"time_bucket('1 day', t, '{TZ}')"


def hour_pivot(expr, table="gw_data", where="$__timeFilter(t)"):
    cols = ",\n".join(f"  avg({expr}) FILTER (WHERE extract(hour FROM {LOCAL}) = {h}) AS \"{h}\"" for h in range(24))
    return f"SELECT {DAY} AS time,\n{cols}\nFROM {table} WHERE {where} GROUP BY 1 ORDER BY 1"


def year_pivot(expr_by_year, xcol, xexpr, source, order):
    cols = ",\n".join(f"  {expr_by_year.format(y=y)} AS \"{y}\"" for y in YEARS)
    return f"SELECT {xexpr} AS \"{xcol}\",\n{cols}\nFROM {source} GROUP BY {order} ORDER BY {order}"


# ================================================================== 1. LIVE
def live_dashboard():
    L = Layout()
    L.row("⚡ Right now")
    latest = "FROM live ORDER BY t DESC LIMIT 1"
    L.add(stat("PV production", f"SELECT p_w {latest}", "watt", C["pv"], "Current PV power (10 s stream)", None, graph=False), 4, 4)
    L.add(stat("House consumption", f"SELECT c_w {latest}", "watt", C["cons"], "Current total consumption", None), 4, 4)
    L.add(stat("Grid import", f"SELECT i_w {latest}", "watt", C["import"], "Power drawn from the grid", None), 4, 4)
    L.add(stat("Feed-in", f"SELECT e_w {latest}", "watt", C["export"], "Power exported to the grid", None), 4, 4)
    L.add(stat("Self-sufficiency now", f"SELECT CASE WHEN c_w > 0 THEN 100 * least(p_w, c_w) / c_w END {latest}",
               "percent", None, "Share of current consumption covered by PV", 0, thresholds=pct_thresholds()), 4, 4)
    L.add(stat("Data age", "SELECT extract(epoch FROM now() - max(t)) FROM live", "s", None,
               "Seconds since the last live sample. >60 s means the collector or gateway is lagging.", 0,
               thresholds=[{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 60},
                           {"color": STATUS["bad"], "value": 300}]), 4, 4)

    L.row("📅 Today")
    today = f"FROM gw_data WHERE {TODAY}"
    L.add(stat("Produced today", f"SELECT sum(p_wh)/1000 {today}", "kwatth", C["pv"]), 3, 4)
    L.add(stat("Consumed today", f"SELECT sum(c_wh)/1000 {today}", "kwatth", C["cons"]), 3, 4)
    L.add(stat("Imported today", f"SELECT sum(i_wh)/1000 {today}", "kwatth", C["import"]), 3, 4)
    L.add(stat("Fed in today", f"SELECT sum(e_wh)/1000 {today}", "kwatth", C["export"]), 3, 4)
    L.add(stat("Self-sufficiency today", f"SELECT 100 * (1 - sum(i_wh) / nullif(sum(c_wh),0)) {today}", "percent",
               None, "Autarky: 1 − import / consumption", 0, thresholds=pct_thresholds()), 3, 4)
    L.add(stat("Self-consumption today", f"SELECT 100 * (1 - sum(e_wh) / nullif(sum(p_wh),0)) {today}", "percent",
               None, "Share of PV production used on site", 0, thresholds=pct_thresholds()), 3, 4)
    L.add(stat("Forecast rest of today", f"""SELECT sum(p_w) * 0.25 / 1000 FROM forecast
        WHERE t >= now() AND t < (date_trunc('day', now() AT TIME ZONE '{TZ}') + interval '1 day') AT TIME ZONE '{TZ}'""",
               "kwatth", C["fc"], "Expected remaining PV production today (Solar Manager forecast)"), 3, 4)
    L.add(stat("Forecast tomorrow", f"""SELECT sum(p_w) * 0.25 / 1000 FROM forecast
        WHERE t >= (date_trunc('day', now() AT TIME ZONE '{TZ}') + interval '1 day') AT TIME ZONE '{TZ}'
          AND t <  (date_trunc('day', now() AT TIME ZONE '{TZ}') + interval '2 day') AT TIME ZONE '{TZ}'""",
               "kwatth", C["fc"], "Expected PV production tomorrow"), 3, 4)

    L.row("📈 Power flow")
    L.add(timeseries("Live power flow", [
        """SELECT $__timeGroupAlias(t, $__interval), avg(p_w) AS "PV production", avg(c_w) AS "Consumption",
           avg(i_w) AS "Grid import", avg(e_w) AS "Feed-in"
           FROM (SELECT t, p_w, c_w, i_wh*12 AS i_w, e_wh*12 AS e_w FROM gw_data
                 WHERE $__timeFilter(t) AND t < (SELECT coalesce(min(t), now()) FROM live)
                 UNION ALL SELECT t, p_w, c_w, i_w, e_w FROM live WHERE $__timeFilter(t)) x GROUP BY 1 ORDER BY 1"""],
        "watt", {"PV production": C["pv"], "Consumption": C["cons"], "Grid import": C["import"], "Feed-in": C["export"]},
        "10-second stream (5-min history before the collector started), averaged to panel resolution", fill=12, legend_calcs=["mean", "max"]), 16, 10)
    L.add(timeseries("Grid exchange (import ↑ / feed-in ↓)", [
        """SELECT $__timeGroupAlias(t, $__interval), avg(i_w) AS "Grid import", avg(e_w) AS "Feed-in"
           FROM (SELECT t, p_w, c_w, i_wh*12 AS i_w, e_wh*12 AS e_w FROM gw_data
                 WHERE $__timeFilter(t) AND t < (SELECT coalesce(min(t), now()) FROM live)
                 UNION ALL SELECT t, p_w, c_w, i_w, e_w FROM live WHERE $__timeFilter(t)) x GROUP BY 1 ORDER BY 1"""],
        "watt", {"Grid import": C["import"], "Feed-in": C["export"]}, "Feed-in is drawn below the axis",
        negative=["Feed-in"], fill=30), 8, 10)

    L.add(timeseries("Today: PV actual vs forecast", [
        f"""SELECT t AS time, p_w AS "PV actual" FROM gw_data
            WHERE t >= date_trunc('day', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}' ORDER BY 1""",
        f"""SELECT t AS time, p_w AS "Forecast", p_w_min AS "Forecast min", p_w_max AS "Forecast max" FROM forecast
            WHERE t >= date_trunc('day', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}'
              AND t <  (date_trunc('day', now() AT TIME ZONE '{TZ}') + interval '1 day') AT TIME ZONE '{TZ}' ORDER BY 1"""],
        "watt", {"PV actual": C["pv"], "Forecast": C["fc"]}, "5-min PV power vs the 15-min forecast with its min/max band",
        dashed=["Forecast"], band=("Forecast min", "Forecast max", C["fc"]), fill=20), 12, 9)
    L.panels[-1]["timeFrom"] = "now/d"
    L.panels[-1]["hideTimeOverride"] = True
    L.add(timeseries("Today: consumption covered by PV vs grid", [
        f"""SELECT t AS time, greatest(c_w - (i_wh * 12), 0) AS "From PV", i_wh * 12 AS "From grid"
            FROM gw_data WHERE {TODAY} ORDER BY 1"""],
        "watt", {"From PV": C["self"], "From grid": C["import"]},
        "Consumption split into self-consumed PV and grid import (5-min averages)", stack=True, fill=60), 12, 9)
    L.panels[-1]["timeFrom"] = "now/d"
    L.panels[-1]["hideTimeOverride"] = True

    L.row("🔌 Devices & system")
    L.add(base("bargauge", "Device power (live)", tgt("""
        SELECT DISTINCT ON (l.device_id) coalesce(nullif(d.tag,''), d.device_group || ' · ' || d.device_type) AS device,
               l.power FROM live_device l LEFT JOIN devices d USING (device_id)
        ORDER BY l.device_id, l.t DESC"""), "Latest power per device", "watt", None,
        color={"mode": "fixed", "fixedColor": C["cons"]},
        transformations=[{"id": "rowsToFields", "options": {"mappings": [{"fieldName": "device", "handlerKey": "field.name"},
                                                                         {"fieldName": "power", "handlerKey": "field.value"}]}}],
        options={"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True, "valueMode": "text",
                 "namePlacement": "top", "sizing": "auto", "minVizHeight": 16, "maxVizHeight": 30,
                 "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}), 10, 7)
    L.add(table("Devices", """
        SELECT coalesce(nullif(tag,''), device_group) AS "Device", device_type AS "Type", signal AS "Signal",
               ip AS "IP", priority AS "Priority",
               CASE WHEN jsonb_array_length(coalesce(error_codes,'[]')) = 0 THEN 'none' ELSE error_codes::text END AS "Errors",
               seen_at AS "Checked" FROM devices ORDER BY priority, device_type""",
        overrides=[{"matcher": {"id": "byName", "options": "Signal"},
                    "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                                   {"id": "mappings", "value": [{"type": "value", "options": {
                                       "connected": {"text": "● connected", "color": STATUS["good"]},
                                       "disconnected": {"text": "▲ disconnected", "color": STATUS["bad"]}}}]}]}]), 14, 7)
    L.newline()
    L.add(stat("Gateway", "SELECT signal FROM gateway_status ORDER BY t DESC LIMIT 1", None, None,
               "Gateway cloud connection", text_mode="value",
               mappings=[{"type": "value", "options": {"connected": {"text": "● connected", "color": STATUS["good"]},
                                                       "disconnected": {"text": "▲ offline", "color": STATUS["bad"]}}}],
               thresholds=[{"color": "text", "value": None}]), 6, 4)
    L.add(stat("Firmware", "SELECT firmware FROM gateway_status ORDER BY t DESC LIMIT 1", None, None, text_mode="value"), 6, 4)
    L.add(stat("PV peak today", f"SELECT max(p_w) {today}", "watt", C["pv"], decimals=None), 6, 4)
    L.add(stat("Load peak today", f"SELECT max(c_w) {today}", "watt", C["cons"], decimals=None), 6, 4)

    return dashboard("solar-live", "☀️ Solar Manager · Live", L, ["live"], "now-6h", "10s",
                     desc="Real-time power flows, today's energy balance and PV forecast")


# ================================================================== 2. ENERGY ANALYTICS
def energy_dashboard():
    L = Layout()
    rng = "FROM gw_daily WHERE $__timeFilter(day)"
    L.row("Σ Selected period")
    L.add(stat("Production", f"SELECT sum(prod_kwh) {rng}", "kwatth", C["pv"], decimals=0), 3, 4)
    L.add(stat("Consumption", f"SELECT sum(cons_kwh) {rng}", "kwatth", C["cons"], decimals=0), 3, 4)
    L.add(stat("Grid import", f"SELECT sum(import_kwh) {rng}", "kwatth", C["import"], decimals=0), 3, 4)
    L.add(stat("Feed-in", f"SELECT sum(export_kwh) {rng}", "kwatth", C["export"], decimals=0), 3, 4)
    L.add(stat("Self-sufficiency", f"SELECT 100*(1 - sum(import_kwh)/nullif(sum(cons_kwh),0)) {rng}", "percent", None,
               "Autarky = 1 − import / consumption", 0, thresholds=pct_thresholds()), 3, 4)
    L.add(stat("Self-consumption rate", f"SELECT 100*(1 - sum(export_kwh)/nullif(sum(prod_kwh),0)) {rng}", "percent",
               None, "Share of PV energy used on site", 0, thresholds=pct_thresholds()), 3, 4)
    L.add(stat("Avg per day", f"SELECT avg(cons_kwh) {rng}", "kwatth", C["cons"], "Average daily consumption"), 3, 4)
    L.add(stat("Base load (night)", """SELECT percentile_cont(0.1) WITHIN GROUP (ORDER BY c_w) FROM gw_data
        WHERE $__timeFilter(t) AND extract(hour FROM t AT TIME ZONE 'Europe/Zurich') BETWEEN 1 AND 4""", "watt",
               C["cons"], "10th percentile of consumption between 01:00 and 05:00 – always-on standby load", 0), 3, 4)

    L.row("📊 Daily energy balance")
    L.add(timeseries("Daily production vs consumption", [
        f"""SELECT day AS time, prod_kwh AS "PV production", cons_kwh AS "Consumption" {rng} ORDER BY 1"""],
        "kwatth", {"PV production": C["pv"], "Consumption": C["cons"]}, bars=True, legend_calcs=["sum", "mean", "max"]), 24, 9)
    L.add(timeseries("Where consumption came from", [
        f"""SELECT day AS time, greatest(cons_kwh - import_kwh, 0) AS "Own PV", import_kwh AS "Grid import" {rng} ORDER BY 1"""],
        "kwatth", {"Own PV": C["self"], "Grid import": C["import"]}, "Daily consumption split by source",
        stack=True, bars=True, legend_calcs=["sum"]), 12, 9)
    L.add(timeseries("Where production went", [
        f"""SELECT day AS time, greatest(prod_kwh - export_kwh, 0) AS "Self-consumed", export_kwh AS "Feed-in" {rng} ORDER BY 1"""],
        "kwatth", {"Self-consumed": C["self"], "Feed-in": C["export"]}, "Daily PV production split by use",
        stack=True, bars=True, legend_calcs=["sum"]), 12, 9)
    L.add(timeseries("Self-sufficiency & self-consumption rate (daily)", [
        f"""SELECT day AS time, 100*(1 - import_kwh/nullif(cons_kwh,0)) AS "Self-sufficiency",
                   100*(1 - export_kwh/nullif(prod_kwh,0)) AS "Self-consumption rate" {rng} ORDER BY 1"""],
        "percent", {"Self-sufficiency": C["self"], "Self-consumption rate": C["pv"]}, fill=0, minv=0,
        legend_calcs=["mean", "min", "max"]), 24, 8)
    L.panels[-1]["fieldConfig"]["defaults"]["max"] = 100

    L.row("🗓️ Months & years")
    L.add(barchart("Monthly energy", f"""
        SELECT to_char(time_bucket('1 month', day, '{TZ}') AT TIME ZONE '{TZ}', 'YYYY-MM') AS "Month",
               sum(prod_kwh) AS "PV production", sum(cons_kwh) AS "Consumption",
               sum(import_kwh) AS "Grid import", sum(export_kwh) AS "Feed-in"
        FROM gw_daily WHERE day > now() - interval '24 months' GROUP BY 1 ORDER BY 1""", "kwatth",
        {"PV production": C["pv"], "Consumption": C["cons"], "Grid import": C["import"], "Feed-in": C["export"]},
        decimals=0, label_rotation=-45), 24, 10)
    L.panels[-1]["title"] = "Monthly energy (last 24 months)"
    L.add(barchart("Monthly PV production by year", year_pivot(
        "sum(prod_kwh) FILTER (WHERE extract(year FROM day AT TIME ZONE 'Europe/Zurich') = {y})", "Month",
        "to_char(day AT TIME ZONE 'Europe/Zurich', 'MM Mon')", "gw_daily", "1"),
        "kwatth", {str(y): YEAR_COLORS[i % 6] for i, y in enumerate(YEARS)},
        "Year-over-year comparison, independent of the time picker", decimals=0), 12, 9)
    L.add(barchart("Monthly consumption by year", year_pivot(
        "sum(cons_kwh) FILTER (WHERE extract(year FROM day AT TIME ZONE 'Europe/Zurich') = {y})", "Month",
        "to_char(day AT TIME ZONE 'Europe/Zurich', 'MM Mon')", "gw_daily", "1"),
        "kwatth", {str(y): YEAR_COLORS[i % 6] for i, y in enumerate(YEARS)},
        "Year-over-year comparison, independent of the time picker", decimals=0), 12, 9)
    L.add(table("Yearly summary", f"""
        SELECT extract(year FROM day AT TIME ZONE '{TZ}')::int::text AS "Year",
               round(sum(prod_kwh)::numeric,0) AS "Production kWh", round(sum(cons_kwh)::numeric,0) AS "Consumption kWh",
               round(sum(import_kwh)::numeric,0) AS "Import kWh", round(sum(export_kwh)::numeric,0) AS "Feed-in kWh",
               round((100*(1 - sum(import_kwh)/nullif(sum(cons_kwh),0)))::numeric,1) AS "Self-sufficiency %",
               round((100*(1 - sum(export_kwh)/nullif(sum(prod_kwh),0)))::numeric,1) AS "Self-consumption %",
               count(*) AS "Days"
        FROM gw_daily GROUP BY 1 ORDER BY 1 DESC""",
        "All years, independent of the time picker",
        overrides=[{"matcher": {"id": "byRegexp", "options": ".*%"},
                    "properties": [{"id": "custom.cellOptions", "value": {"type": "gauge", "mode": "basic"}},
                                   {"id": "min", "value": 0}, {"id": "max", "value": 100},
                                   {"id": "color", "value": {"mode": "fixed", "fixedColor": C["self"]}}]}]), 24, 6)

    L.row("🔥 Patterns")
    L.add(heatmap("Consumption heatmap (avg kW, day × hour)", hour_pivot("c_w/1000"), "kwatt",
                  "Average consumption per local hour of each day"), 12, 10)
    L.add(heatmap("Production heatmap (avg kW, day × hour)", hour_pivot("p_w/1000"), "kwatt",
                  "Average PV power per local hour of each day", scheme="YlOrBr"), 12, 10)
    L.add(barchart("Average daily profile", f"""
        SELECT lpad(extract(hour FROM {LOCAL})::text, 2, '0') || 'h' AS "Hour",
               avg(p_w)/1000 AS "PV production", avg(c_w)/1000 AS "Consumption"
        FROM gw_data WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1""", "kwatt",
        {"PV production": C["pv"], "Consumption": C["cons"]}, "Average power per hour of day over the selected period",
        decimals=2), 12, 9)
    L.add(barchart("Weekday vs weekend consumption profile", f"""
        SELECT lpad(extract(hour FROM {LOCAL})::text, 2, '0') || 'h' AS "Hour",
               avg(c_w) FILTER (WHERE extract(isodow FROM {LOCAL}) < 6)/1000 AS "Weekday",
               avg(c_w) FILTER (WHERE extract(isodow FROM {LOCAL}) >= 6)/1000 AS "Weekend"
        FROM gw_data WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1""", "kwatt",
        {"Weekday": C["cons"], "Weekend": C["import"]}, decimals=2), 12, 9)
    L.add(barchart("Consumption by weekday", f"""
        SELECT to_char(day AT TIME ZONE '{TZ}', 'ID Dy') AS "Weekday", avg(cons_kwh) AS "Avg consumption",
               avg(prod_kwh) AS "Avg production"
        {rng} GROUP BY 1 ORDER BY 1""", "kwatth", {"Avg consumption": C["cons"], "Avg production": C["pv"]},
        "Average daily energy per weekday"), 8, 9)
    L.add(base("histogram", "Consumption power distribution", tgt(
        "SELECT c_w/1000 AS \"Consumption kW\" FROM gw_data WHERE $__timeFilter(t)"),
        "How often the house draws each power level (5-min averages)", "kwatt", 1,
        color={"mode": "fixed", "fixedColor": C["cons"]}, custom={"fillOpacity": 80, "lineWidth": 0},
        options={"bucketCount": 40, "combine": False, "legend": {"showLegend": False}}), 8, 9)
    L.add(base("trend", "Load duration curve", tgt("""
        SELECT 100.0 * (row_number() OVER (ORDER BY c_w DESC) - 1) / count(*) OVER () AS "Share of time",
               c_w AS "Consumption" FROM gw_data WHERE $__timeFilter(t) ORDER BY 1"""),
        "Consumption sorted from highest to lowest: the house draws at least this power for x % of the time "
        "(left = peaks, right = base load)", "watt", None,
        overrides=[{"matcher": {"id": "byName", "options": "Share of time"},
                    "properties": [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 0}]}],
        color={"mode": "fixed", "fixedColor": C["cons"]},
        custom={"drawStyle": "line", "lineWidth": 2, "fillOpacity": 25, "gradientMode": "opacity", "showPoints": "never", "axisSoftMin": 0},
        options={"xField": "Share of time", "legend": {"showLegend": False}, "tooltip": {"mode": "single"}}), 8, 9)

    L.row("🏆 Records")
    rec_ov = [{"matcher": {"id": "byName", "options": "Day"}, "properties": [{"id": "unit", "value": "time:YYYY-MM-DD ddd"}]}]
    L.add(table("Top 10 production days", """SELECT day AS "Day", round(prod_kwh::numeric,1) AS "Production kWh",
        round(peak_prod_w::numeric) AS "Peak W" FROM gw_daily ORDER BY prod_kwh DESC NULLS LAST LIMIT 10""",
        "All-time", rec_ov), 8, 9)
    L.add(table("Top 10 consumption days", """SELECT day AS "Day", round(cons_kwh::numeric,1) AS "Consumption kWh",
        round(import_kwh::numeric,1) AS "Import kWh" FROM gw_daily WHERE samples > 200
        ORDER BY cons_kwh DESC NULLS LAST LIMIT 10""", "All-time", rec_ov), 8, 9)
    L.add(table("Most self-sufficient days", """SELECT day AS "Day",
        round((100*(1 - import_kwh/nullif(cons_kwh,0)))::numeric,1) AS "Self-sufficiency %",
        round(prod_kwh::numeric,1) AS "Production kWh" FROM gw_daily WHERE samples > 200
        ORDER BY 2 DESC NULLS LAST LIMIT 10""", "All-time", rec_ov), 8, 9)

    return dashboard("solar-energy", "📊 Solar Manager · Energy Analytics", L, ["analytics"], "now-30d", "15m",
                     desc="Daily, monthly and yearly energy balance, autarky and consumption patterns")


# ================================================================== 3. PV & FORECAST
def pv_dashboard():
    L = Layout()
    inv = "(SELECT device_id FROM devices WHERE device_type = 'inverter' LIMIT 1)"
    L.row("☀️ Lifetime & period")
    L.add(stat("Inverter lifetime yield", f"""SELECT e_wh_total/1e6 FROM device_data WHERE device_id = {inv}
        AND e_wh_total IS NOT NULL ORDER BY t DESC LIMIT 1""", "mwatth", C["pv"], "Inverter lifetime energy counter", 2), 4, 4)
    L.add(stat("Production (period)", "SELECT sum(prod_kwh) FROM gw_daily WHERE $__timeFilter(day)", "kwatth", C["pv"], decimals=0), 4, 4)
    L.add(stat("Best day (period)", "SELECT max(prod_kwh) FROM gw_daily WHERE $__timeFilter(day)", "kwatth", C["pv"]), 4, 4)
    L.add(stat("Peak power (period)", "SELECT max(p_w) FROM gw_data WHERE $__timeFilter(t)", "watt", C["pv"], decimals=None), 4, 4)
    L.add(stat("Production this year", f"""SELECT sum(prod_kwh) FROM gw_daily
        WHERE day >= date_trunc('year', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}'""", "kwatth", C["pv"], decimals=0), 4, 4)
    L.add(stat("Forecast accuracy (period)", """
        WITH a AS (SELECT time_bucket('1 day', t, 'Europe/Zurich') d, sum(p_wh)/1000 act FROM gw_data
                   WHERE $__timeFilter(t) GROUP BY 1),
             f AS (SELECT time_bucket('1 day', t, 'Europe/Zurich') d, sum(p_w)*0.25/1000 fc FROM forecast_first
                   WHERE $__timeFilter(t) AND t < now() GROUP BY 1)
        SELECT 100 - 100 * sum(abs(fc - act)) / nullif(sum(act),0) FROM a JOIN f USING (d)""", "percent", None,
        "100 − weighted absolute error of the day-ahead forecast (needs a few days of collected forecasts)", 0,
        thresholds=pct_thresholds()), 4, 4)
    L.panels[-1]["fieldConfig"]["defaults"]["noValue"] = "collecting…"

    L.row("🔮 Forecast")
    fc_panel = base("trend", "PV forecast – next 48 h", tgt("""
        SELECT extract(epoch FROM coalesce(f.t, a.t)) * 1000 AS "Time", f.p_w AS "Forecast", f.p_w_min AS "min",
               f.p_w_max AS "max", a.p_w AS "PV actual"
        FROM (SELECT t, p_w, p_w_min, p_w_max FROM forecast
              WHERE t >= now() - interval '12 hours' AND t <= now() + interval '48 hours') f
        FULL OUTER JOIN (SELECT t, p_w FROM gw_data WHERE t >= now() - interval '12 hours') a USING (t)
        ORDER BY 1"""),
        "Expected PV power with min/max band (15-min), past 12 h actuals overlaid. Independent of the time picker.",
        "watt", None, color={"mode": "palette-classic"},
        custom={"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0, "showPoints": "never", "spanNulls": True,
                "lineInterpolation": "smooth"},
        overrides=color_overrides({"Forecast": C["fc"], "PV actual": C["pv"]}) + [
            {"matcher": {"id": "byName", "options": "Time"}, "properties": [{"id": "unit", "value": "time:ddd HH:mm"}]},
            {"matcher": {"id": "byName", "options": "Forecast"},
             "properties": [{"id": "custom.lineStyle", "value": {"fill": "dash", "dash": [8, 6]}}]},
            {"matcher": {"id": "byName", "options": "PV actual"}, "properties": [{"id": "custom.fillOpacity", "value": 20}]},
            {"matcher": {"id": "byName", "options": "max"},
             "properties": [{"id": "custom.fillBelowTo", "value": "min"}, {"id": "custom.lineWidth", "value": 0},
                            {"id": "custom.fillOpacity", "value": 18},
                            {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}},
                            {"id": "color", "value": {"mode": "fixed", "fixedColor": C["fc"]}}]},
            {"matcher": {"id": "byName", "options": "min"},
             "properties": [{"id": "custom.lineWidth", "value": 0},
                            {"id": "custom.hideFrom", "value": {"legend": True, "tooltip": False, "viz": False}},
                            {"id": "color", "value": {"mode": "fixed", "fixedColor": C["fc"]}}]}],
        options={"xField": "Time", "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                 "tooltip": {"mode": "multi"}})
    L.add(fc_panel, 16, 9)
    L.add(barchart("Daily forecast (kWh)", f"""
        SELECT to_char(time_bucket('1 day', t, '{TZ}') AT TIME ZONE '{TZ}', 'Dy DD.MM') AS "Day",
               sum(p_w)*0.25/1000 AS "Forecast", sum(p_w_min)*0.25/1000 AS "Low", sum(p_w_max)*0.25/1000 AS "High"
        FROM forecast WHERE t >= date_trunc('day', now() AT TIME ZONE '{TZ}') AT TIME ZONE '{TZ}'
        GROUP BY time_bucket('1 day', t, '{TZ}') , 1 ORDER BY time_bucket('1 day', t, '{TZ}')""", "kwatth",
        {"Forecast": C["fc"], "Low": C["cons"], "High": C["pv"]}, "Forecast energy per upcoming day with low/high scenario",
        show_values="auto"), 8, 9)
    L.add(timeseries("Day-ahead forecast vs actual (daily)", [
        "SELECT time_bucket('1 day', t, 'Europe/Zurich') AS time, sum(p_wh)/1000 AS \"PV actual\" FROM gw_data "
        "WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1",
        "SELECT time_bucket('1 day', t, 'Europe/Zurich') AS time, sum(p_w)*0.25/1000 AS \"Day-ahead forecast\" "
        "FROM forecast_first WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1"],
        "kwatth", {"PV actual": C["pv"], "Day-ahead forecast": C["fc"]},
        "Forecast as first published ≥12 h ahead vs measured production. Fills up as the collector runs.", bars=True), 24, 8)

    L.row("📈 Production history")
    L.add(timeseries("PV power", ["SELECT $__timeGroupAlias(t, $__interval), avg(p_w) AS \"PV production\", "
                                  "max(p_w) AS \"Peak\" FROM gw_data WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1"],
                     "watt", {"PV production": C["pv"], "Peak": C["fc"]}, "Average and peak PV power per interval",
                     dashed=["Peak"], fill=25), 16, 9)
    L.add(base("trend", "Cumulative production by year", tgt(year_pivot(
        "CASE WHEN count(*) FILTER (WHERE extract(year FROM day AT TIME ZONE 'Europe/Zurich') = {y}) > 0 THEN "
        "sum(sum(prod_kwh) FILTER (WHERE extract(year FROM day AT TIME ZONE 'Europe/Zurich') = {y})) "
        "OVER (ORDER BY extract(doy FROM day AT TIME ZONE 'Europe/Zurich')) END",
        "Day of year", "extract(doy FROM day AT TIME ZONE 'Europe/Zurich')", "gw_daily", "1")),
        "Running total of PV production through each calendar year", "kwatth", 0,
        overrides=color_overrides({str(y): YEAR_COLORS[i % 6] for i, y in enumerate(YEARS)}) +
        [{"matcher": {"id": "byName", "options": "Day of year"}, "properties": [{"id": "unit", "value": "none"}]}],
        color={"mode": "palette-classic"},
        custom={"drawStyle": "line", "lineWidth": 2, "fillOpacity": 0, "showPoints": "never", "spanNulls": False},
        options={"xField": "Day of year", "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom"},
                 "tooltip": {"mode": "multi"}}), 8, 9)
    L.add(table("Production matrix (kWh per month)", year_pivot(
        "round(sum(prod_kwh) FILTER (WHERE extract(year FROM day AT TIME ZONE 'Europe/Zurich') = {y})::numeric, 0)",
        "Month", "to_char(day AT TIME ZONE 'Europe/Zurich', 'MM Mon')", "gw_daily", "1"),
        "Each cell coloured by magnitude", overrides=[{"matcher": {"id": "byRegexp", "options": "^20\\d\\d$"},
            "properties": [{"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}},
                           {"id": "color", "value": {"mode": "continuous-blues"}}, {"id": "unit", "value": "suffix: kWh"},
                           {"id": "decimals", "value": 0}]}], footer=True), 12, 13)
    L.add(heatmap("PV heatmap (avg kW, day × hour)", hour_pivot("p_w/1000"), "kwatt", scheme="YlOrBr"), 12, 13)

    L.row("⚙️ Inverter")
    L.add(timeseries("Inverter power & production limit", [
        f"SELECT $__timeGroupAlias(t, $__interval), avg(power) AS \"Inverter power\" FROM device_data "
        f"WHERE device_id = {inv} AND $__timeFilter(t) GROUP BY 1 ORDER BY 1"],
        "watt", {"Inverter power": C["pv"]}, fill=25), 16, 8)
    L.add(timeseries("Inverter power limit (target %)", [
        f"SELECT $__timeGroupAlias(t, $__interval), min(target_percent) AS \"Target %\" FROM device_data "
        f"WHERE device_id = {inv} AND $__timeFilter(t) GROUP BY 1 ORDER BY 1"],
        "percent", {"Target %": C["fc"]}, "Below 100 % means Solar Manager was curtailing the inverter",
        fill=0, line_interp="stepAfter"), 8, 8)
    L.panels[-1]["fieldConfig"]["defaults"]["max"] = 105

    return dashboard("solar-pv", "☀️ Solar Manager · PV & Forecast", L, ["pv", "forecast"], "now-14d", "15m",
                     desc="PV production history, inverter, year-over-year and forecast accuracy", time_to="now+2d")


# ================================================================== 4. GRID & COSTS
def cost_dashboard():
    L = Layout()
    # Example Swiss single-rate tariff (Rp./kWh excl. MWST): Energie 11.70 summer / 14.70 winter, Netz 7.20, Abgaben 3.68;
    # Grundpreis 3.00 + Messtarif 6.00 CHF/month. No HT/NT split. Adjust the defaults to your utility's tariff.
    variables = [
        textbox("energy_summer", "Energie Sommer (CHF/kWh)", "0.117", "01.04.–30.09., excl. MWST"),
        textbox("energy_winter", "Energie Winter (CHF/kWh)", "0.147", "01.10.–31.03., excl. MWST"),
        textbox("grid_fee", "Netznutzung (CHF/kWh)", "0.072", "excl. MWST"),
        textbox("levies", "Abgaben (CHF/kWh)", "0.0368",
                "Gemeinde 0.65 + Pronovo 2.30 + Swissgrid SDL 0.27 + Stromreserve 0.41 + Solidarisierte Kosten 0.05 Rp."),
        textbox("fixed_month", "Grund- + Messpreis (CHF/Mt)", "9.00", "Grundpreis 3.00 + Messtarif 6.00, excl. MWST"),
        textbox("price_feedin", "Rücklieferung (CHF/kWh)", "0.10", "Check your utility's feed-in tariff (Einspeisevergütung)"),
        {"type": "custom", "name": "vat", "label": "MWST", "query": "inkl. 8.1 % : 1.081, exkl. : 1",
         "current": {"text": "inkl. 8.1 %", "value": "1.081"},
         "options": [{"text": "inkl. 8.1 %", "value": "1.081", "selected": True}, {"text": "exkl.", "value": "1", "selected": False}],
         "hide": 0, "description": "Apply Swiss VAT to purchase costs (feed-in revenue is shown without VAT)"},
    ]
    # One row per local day; all costs are linear in daily kWh because the tariff has no time-of-day component.
    E = f"""FROM (SELECT day, import_kwh, export_kwh, cons_kwh, prod_kwh,
          CASE WHEN extract(month FROM day AT TIME ZONE '{TZ}') BETWEEN 4 AND 9 THEN $energy_summer ELSE $energy_winter END AS e_price,
          extract(day FROM date_trunc('month', day AT TIME ZONE '{TZ}') + interval '1 month - 1 day') AS dim
        FROM gw_daily WHERE $__timeFilter(day)) x"""
    ENERGY = "import_kwh * e_price * $vat"
    GRID = "import_kwh * $grid_fee * $vat"
    LEVY = "import_kwh * $levies * $vat"
    FIXED = "$fixed_month / dim * $vat"
    BILL = f"({ENERGY} + {GRID} + {LEVY} + {FIXED})"
    FEED = "export_kwh * $price_feedin"
    SAVED = "greatest(cons_kwh - import_kwh, 0) * (e_price + $grid_fee + $levies) * $vat"
    CHF = "suffix: CHF"
    comp_colors = {"Energie": "#e76624", "Netznutzung": "#338ced", "Abgaben": "#d28e05", "Grund-/Messpreis": "#9887ef",
                   "Rücklieferung": C["export"]}

    L.add(text("ℹ️ Tarif & Messbereich", (
        "Example single-rate tariff (**edit the variables above** to match your utility): Energie 11.70 Rp. summer (Apr–Sep) / "
        "14.70 Rp. winter (Oct–Mar), Netznutzung 7.20 Rp., Abgaben 3.68 Rp., fixed 9.00 CHF/month – all excl. MWST; no HT/NT split. "
        "⚠️ Costs are computed from the grid meter connected to Solar Manager. If that meter measures a whole building "
        "(e.g. a ZEV/EVG), these figures are the **building-level** grid cost, not an individual unit's bill.")), 24, 4)

    L.row("💰 Selected period")
    L.add(stat("Grid bill", f"SELECT sum({BILL}) {E}", CHF, C["import"], "Energie + Netz + Abgaben + fixed charges", 0), 4, 4)
    L.add(stat("Feed-in revenue", f"SELECT sum({FEED}) {E}", CHF, C["export"], decimals=0), 4, 4)
    L.add(stat("Net energy cost", f"SELECT sum({BILL}) - sum({FEED}) {E}", CHF, C["cons"], decimals=0), 4, 4)
    L.add(stat("Saved by PV", f"SELECT sum({SAVED}) {E}", CHF, C["self"],
               "Self-consumed PV valued at the full variable tariff (Energie + Netz + Abgaben)", 0), 4, 4)
    L.add(stat("Total PV benefit", f"SELECT sum({SAVED}) + sum({FEED}) {E}", CHF, C["pv"], "Savings + feed-in revenue", 0), 4, 4)
    L.add(stat("Effective price", f"SELECT 100 * sum({BILL}) / nullif(sum(import_kwh), 0) {E}", "suffix: Rp./kWh", C["import"],
               "Grid bill ÷ imported kWh, including fixed charges", 2), 4, 4)

    L.row("📆 Costs over time")
    L.add(timeseries("Daily grid cost by component (feed-in ↓)", [
        f"""SELECT day AS time, {ENERGY} AS "Energie", {GRID} AS "Netznutzung", {LEVY} AS "Abgaben",
                   {FIXED} AS "Grund-/Messpreis", {FEED} AS "Rücklieferung" {E} ORDER BY 1"""],
        CHF, comp_colors, "Stacked purchase cost per day; feed-in revenue drawn below the axis",
        stack=True, bars=True, negative=["Rücklieferung"], decimals=2), 16, 9)
    L.panels[-1]["fieldConfig"]["overrides"].append({"matcher": {"id": "byName", "options": "Rücklieferung"},
                                                     "properties": [{"id": "custom.stacking", "value": {"mode": "none", "group": "B"}}]})
    L.add(base("piechart", "Bill breakdown", tgt(
        f"""SELECT sum({ENERGY}) AS "Energie", sum({GRID}) AS "Netznutzung", sum({LEVY}) AS "Abgaben",
                   sum({FIXED}) AS "Grund-/Messpreis" {E}"""),
        "Share of each component in the grid bill", CHF, 0, overrides=color_overrides(comp_colors),
        options={"pieType": "donut", "displayLabels": ["percent"], "reduceOptions": {"calcs": ["lastNotNull"], "values": False},
                 "legend": {"displayMode": "table", "placement": "right", "values": ["value", "percent"], "showLegend": True},
                 "tooltip": {"mode": "single"}}), 8, 9)
    chf_cols = {"matcher": {"id": "byRegexp", "options": "^(Energie|Netz|Abgaben|Fix|Bill|Feed-in CHF|Net|Saved).*"},
                "properties": [{"id": "unit", "value": CHF}, {"id": "decimals", "value": 2}]}
    bill_cols = lambda period: f"""
        SELECT to_char(date_trunc('{period}', day AT TIME ZONE '{TZ}'), '{'YYYY-"Q"Q' if period == 'quarter' else 'YYYY-MM'}') AS "{period.title()}",
               round(sum(import_kwh)::numeric, 0) AS "Import kWh",
               sum({ENERGY}) AS "Energie", sum({GRID}) AS "Netznutzung", sum({LEVY}) AS "Abgaben", sum({FIXED}) AS "Fixed",
               sum({BILL}) AS "Bill", round(sum(export_kwh)::numeric, 0) AS "Feed-in kWh", sum({FEED}) AS "Feed-in CHF",
               sum({BILL}) - sum({FEED}) AS "Net", sum({SAVED}) AS "Saved by PV"
        {E} GROUP BY 1 ORDER BY 1 DESC"""
    L.add(table("Quarterly bill estimate", bill_cols("quarter"),
                "Building-level, compare with the invoice structure. Uses the selected time range.",
                overrides=[chf_cols], footer=True), 24, 9)
    L.add(table("Monthly bill estimate", bill_cols("month"), "Uses the selected time range",
                overrides=[chf_cols], footer=True), 24, 9)

    L.row("🔌 Grid")
    L.add(timeseries("Net grid power (import ↑ / feed-in ↓)", [
        "SELECT t AS time, i_wh*12 AS \"Grid import\", e_wh*12 AS \"Feed-in\" FROM gw_data WHERE $__timeFilter(t) ORDER BY 1"],
        "watt", {"Grid import": C["import"], "Feed-in": C["export"]}, "5-min average grid power",
        negative=["Feed-in"], fill=30), 16, 9)
    L.add(barchart("Monthly peak grid demand", f"""
        SELECT to_char(time_bucket('1 month', t, '{TZ}') AT TIME ZONE '{TZ}', 'YYYY-MM') AS "Month",
               max(i_wh*12)/1000 AS "Peak import (5-min avg)"
        FROM gw_data WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1""", "kwatt", {"Peak import (5-min avg)": C["import"]},
        "Relevant for power-based (kW) grid tariffs", label_rotation=-45), 8, 9)
    L.add(heatmap("Grid import heatmap (avg kW, day × hour)", hour_pivot("i_wh*12/1000"), "kwatt", scheme="Oranges"), 12, 10)
    L.add(timeseries("Smart meter counters", [
        """SELECT time_bucket('1 day', d.t) AS time, max(d.i_wh_total)/1000 AS "Meter import", max(d.e_wh_total)/1000 AS "Meter export"
           FROM device_data d JOIN devices v USING (device_id) WHERE v.device_type = 'smart-meter' AND $__timeFilter(d.t)
           GROUP BY 1 ORDER BY 1"""],
        "kwatth", {"Meter import": C["import"], "Meter export": C["export"]}, "Lifetime register readings of the energy meter",
        fill=0, line_interp="linear"), 12, 10)

    return dashboard("solar-costs", "💰 Solar Manager · Grid & Costs", L, ["costs", "grid"], "now-1y", "15m",
                     variables=variables, desc="Grid cost at a configurable tariff, feed-in revenue and PV savings")


# ================================================================== 5. SYSTEM
def system_dashboard():
    L = Layout()
    variables = [{"type": "query", "name": "device", "label": "Device", "datasource": DS, "refresh": 1, "multi": True,
                  "includeAll": True, "current": {"text": "All", "value": "$__all"},
                  "query": "SELECT coalesce(nullif(tag,''), device_group || ' · ' || device_type) AS __text, device_id AS __value FROM devices",
                  "definition": "devices"}]
    L.row("🛰️ Gateway")
    gs = "FROM gateway_status ORDER BY t DESC LIMIT 1"
    signal_map = [{"type": "value", "options": {"connected": {"text": "● connected", "color": STATUS["good"]},
                                                "disconnected": {"text": "▲ offline", "color": STATUS["bad"]}}}]
    L.add(stat("Gateway", f"SELECT signal {gs}", None, None, mappings=signal_map), 4, 4)
    L.add(stat("Firmware", f"SELECT firmware {gs}", None, None), 4, 4)
    L.add(stat("Hardware", f"SELECT hardware {gs}", None, None), 4, 4)
    L.add(stat("License", f"SELECT license {gs}", None, None), 4, 4)
    L.add(stat("Last gateway error", f"SELECT extract(epoch FROM last_error_date)*1000 {gs}", "dateTimeFromNow", None), 4, 4)
    L.add(stat("Installer", f"SELECT installer {gs}", None, None), 4, 4)

    L.row("🩺 Data pipeline")
    fresh = [{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 1800}, {"color": STATUS["bad"], "value": 7200}]
    L.add(stat("Live stream age", "SELECT extract(epoch FROM now() - max(t)) FROM live", "s", None, decimals=0,
               thresholds=[{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 60},
                           {"color": STATUS["bad"], "value": 300}]), 4, 4)
    L.add(stat("5-min data age", "SELECT extract(epoch FROM now() - max(t)) FROM gw_data", "s", None, decimals=0,
               thresholds=fresh), 4, 4)
    L.add(stat("Forecast age", "SELECT extract(epoch FROM now() - max(fetched_at)) FROM forecast", "s", None, decimals=0,
               thresholds=[{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 1800},
                           {"color": STATUS["bad"], "value": 7200}]), 4, 4)
    L.add(stat("History since", "SELECT extract(epoch FROM min(t))*1000 FROM gw_data", "dateTimeAsIsoNoDateIfToday", None), 4, 4)
    L.add(stat("5-min rows", "SELECT count(*) FROM gw_data", "short", None, decimals=0), 4, 4)
    L.add(stat("Collector errors (24 h)", "SELECT count(*) FROM collector_log WHERE level='error' AND t > now() - interval '24 hours'",
               "short", None, decimals=0, thresholds=[{"color": STATUS["good"], "value": None}, {"color": STATUS["warn"], "value": 1},
                                                       {"color": STATUS["bad"], "value": 20}]), 4, 4)
    L.add(timeseries("Data completeness per day", [
        "SELECT time_bucket('1 day', t, 'Europe/Zurich') AS time, 100.0 * count(*) / 288 AS \"Coverage\" "
        "FROM gw_data WHERE $__timeFilter(t) GROUP BY 1 ORDER BY 1"],
        "percent", {"Coverage": C["cons"]}, "Share of expected 5-min samples received (288/day). Gaps = gateway offline.",
        bars=True), 16, 7)
    L.panels[-1]["fieldConfig"]["defaults"]["max"] = 100
    L.add(table("Collector log", "SELECT t AS \"Time\", level AS \"Level\", source AS \"Job\", message AS \"Message\" "
                "FROM collector_log ORDER BY t DESC LIMIT 100"), 8, 7)

    L.row("🔌 Devices")
    L.add(table("Device inventory", """
        SELECT coalesce(nullif(tag,''), device_group) AS "Device", device_type AS "Type", type AS "Category", signal AS "Signal",
               ip AS "IP", mac AS "MAC", priority AS "Priority", created_at AS "Installed", updated_at AS "Config updated",
               jsonb_array_length(coalesce(error_codes,'[]')) AS "Errors" FROM devices ORDER BY priority""",
        overrides=[{"matcher": {"id": "byName", "options": "Signal"},
                    "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                                   {"id": "mappings", "value": signal_map}]}]), 24, 5)
    L.add(timeseries("Device power", [
        """SELECT $__timeGroupAlias(t, $__interval), device_name AS metric, avg(power) AS value
           FROM device_data_named WHERE device_id IN ($device) AND $__timeFilter(t) GROUP BY 1, 2 ORDER BY 1"""],
        "watt", {}, "5-min power per device", fill=10), 16, 9)
    L.add(base("state-timeline", "Device connectivity", tgt(
        """SELECT $__timeGroupAlias(t, '5m'), device_name AS metric, min(CASE WHEN signal = 'connected' THEN 1 ELSE 0 END) AS value FROM device_data_named
           WHERE device_id IN ($device) AND $__timeFilter(t) GROUP BY 1, 2 ORDER BY 1""", "time_series"),
        "Signal state reported in 5-min data",
        mappings=[{"type": "value", "options": {"1": {"text": "connected", "color": STATUS["good"]},
                                                "0": {"text": "offline", "color": STATUS["bad"]}}}],
        options={"showValue": "never", "mergeValues": True, "rowHeight": 0.8, "alignValue": "left",
                 "legend": {"showLegend": False}}), 8, 9)
    L.add(timeseries("Live device power (10 s)", [
        """SELECT $__timeGroupAlias(l.t, $__interval), coalesce(nullif(d.tag,''), d.device_group || ' · ' || d.device_type) AS metric,
           avg(l.power) AS value FROM live_device l LEFT JOIN devices d USING (device_id)
           WHERE l.device_id IN ($device) AND $__timeFilter(l.t) GROUP BY 1, 2 ORDER BY 1"""], "watt", {}, fill=10), 24, 8)

    L.row("📋 Solar Manager cloud overview")
    ov = "FROM overview ORDER BY t DESC LIMIT 1"
    L.add(stat("Cloud autarky 24 h", f"SELECT (raw->'autarchy'->>'last24hr')::float {ov}", "percent", None, decimals=0,
               thresholds=pct_thresholds()), 6, 4)
    L.add(stat("Cloud autarky last month", f"SELECT (raw->'autarchy'->>'lastMonth')::float {ov}", "percent", None, decimals=0,
               thresholds=pct_thresholds()), 6, 4)
    L.add(stat("Cloud autarky last year", f"SELECT (raw->'autarchy'->>'lastYear')::float {ov}", "percent", None, decimals=0,
               thresholds=pct_thresholds()), 6, 4)
    L.add(stat("Cloud autarky overall", f"SELECT (raw->'autarchy'->>'overall')::float {ov}", "percent", None, decimals=0,
               thresholds=pct_thresholds()), 6, 4)

    return dashboard("solar-system", "🛰️ Solar Manager · System & Devices", L, ["system"], "now-7d", "1m",
                     variables=variables, desc="Gateway health, device inventory, connectivity and data pipeline")


# ================================================================== main
def push(dash, url, auth):
    headers = {"Content-Type": "application/json", "Authorization": "Basic " + base64.b64encode(auth.encode()).decode()}

    def call(method, path, body=None):
        req = urllib.request.Request(url + path, data=json.dumps(body).encode() if body else None, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    status, _ = call("GET", f"/api/folders/{FOLDER_UID}")
    if status == 404:
        call("POST", "/api/folders", {"uid": FOLDER_UID, "title": "Solar Manager"})
    status, res = call("POST", "/api/dashboards/db", {"dashboard": dash, "folderUid": FOLDER_UID, "overwrite": True,
                                                      "message": "build_dashboards.py"})
    print(f"{dash['title']}: {status} {res.get('url', res)}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--url", default=os.environ.get("GRAFANA_URL", "http://localhost:3000"))
    ap.add_argument("--auth", default=os.environ.get("GRAFANA_AUTH", "admin:admin"))
    a = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    for d in [live_dashboard(), energy_dashboard(), pv_dashboard(), cost_dashboard(), system_dashboard()]:
        with open(os.path.join(OUT, d["uid"] + ".json"), "w") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
        if a.push:
            push(d, a.url, a.auth)


if __name__ == "__main__":
    main()
