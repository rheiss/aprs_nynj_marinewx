#!/usr/bin/env python3
"""Local dashboard for received CA2RXU LoRa iGate packet and RF statistics."""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import sqlite3
import statistics
import sys
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

from aprs_marinewx_grid import grid_box
from aprs_marinewx_rf_db import KEEP_DAYS, ingest_forever

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data" / "rf_stats.db"
DEFAULT_LOG = "/var/log/lora-igate.log"
DEFAULT_PORT = 8081
DEFAULT_TZ = "America/New_York"
RANGES = {"today": "Today", "7d": "7 days", "30d": "30 days"}
RECENT_LIMIT = 50
MAP_SHAPES = ROOT / "map_shapes.json"
MAP_W = 620
STALE_AFTER = timedelta(minutes=5)   # the collector scans every few seconds


def e(value) -> str:
    return html.escape(str(value), quote=True)


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def range_start(key: str, now: datetime, tz: ZoneInfo) -> datetime:
    local_now = now.astimezone(tz)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = {"today": 0, "7d": 6, "30d": 29}[key]
    return (midnight - timedelta(days=days)).astimezone(timezone.utc)


def station_filter(station: str) -> str:
    value = station.strip().upper()
    if not value:
        return "%"
    if "*" in value or "?" in value:
        return value.replace("*", "%").replace("?", "_")
    return value + "%"


def load(db: sqlite3.Connection, *, range_key: str = "today", station: str = "",
         now: datetime | None = None, tz: ZoneInfo = ZoneInfo(DEFAULT_TZ)) -> dict:
    now = now or datetime.now(timezone.utc)
    since = iso(range_start(range_key, now, tz))
    until = iso(now)
    pattern = station_filter(station)
    where = "ts >= ? AND ts <= ? AND station LIKE ?"
    args = (since, until, pattern)
    rows = db.execute(
        "SELECT id, ts, station, packet_type, path, rssi_dbm, snr_db, freq_offset_hz, "
        "grid, reported_distance_km FROM packets WHERE " + where + " ORDER BY id DESC",
        args).fetchall()
    stations = db.execute(
        "SELECT station, count(*) AS packets, max(ts) AS last, avg(rssi_dbm) AS avg_rssi, "
        "avg(snr_db) AS avg_snr, max(reported_distance_km) AS farthest "
        "FROM packets WHERE " + where + " GROUP BY station ORDER BY packets DESC, station",
        args).fetchall()

    rssi = [r["rssi_dbm"] for r in rows if r["rssi_dbm"] is not None]
    snr = [r["snr_db"] for r in rows if r["snr_db"] is not None]
    distances = [r["reported_distance_km"] for r in rows
                 if r["reported_distance_km"] is not None]
    hours = Counter(parse_ts(r["ts"]).astimezone(tz).hour for r in rows)
    by_grid = Counter(r["grid"] for r in rows if r["grid"])
    grid_stations: dict[str, Counter] = {}
    for r in rows:
        if r["grid"]:
            grid_stations.setdefault(r["grid"], Counter())[r["station"]] += 1
    return {
        "range": range_key, "station": station, "now": now, "tz": tz,
        "packets": rows[:RECENT_LIMIT],
        "stations": [dict(row) for row in stations],
        "grid_counts": by_grid,
        "grid_stations": grid_stations,
        "hours": hours,
        "kpi": {
            "packets": len(rows),
            "stations": len(stations),
            "avg_rssi": statistics.mean(rssi) if rssi else None,
            "avg_snr": statistics.mean(snr) if snr else None,
            "farthest": max(distances) if distances else None,
        },
    }


def load_shapes(path: Path = MAP_SHAPES) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def render_map(d: dict, shapes: dict | None) -> tuple[str, int]:
    if not shapes:
        return '<p class="muted">Map outlines unavailable.</p>', 0
    lon0, lat0, lon1, lat1 = shapes["box"]
    kx = MAP_W / (lon1 - lon0)
    ky = kx / math.cos(math.radians((lat0 + lat1) / 2))
    height = (lat1 - lat0) * ky

    def x(lon):
        return (lon - lon0) * kx

    def y(lat):
        return (lat1 - lat) * ky

    def path(ring):
        return "M" + " L".join(f"{x(lon):.1f} {y(lat):.1f}" for lon, lat in ring) + " Z"

    parts = [f'<svg class="map" viewBox="0 0 {MAP_W} {height:.0f}" role="img" '
             'aria-label="Approximate RF-received station locations by Maidenhead grid square">'
             '<rect width="100%" height="100%" class="water"></rect>']
    parts.extend(f'<path class="land" d="{path(ring)}"></path>' for ring in shapes["land"])
    parts.append(f'<text class="map-label" x="{x(-74.7):.1f}" y="{y(40.0):.1f}">NEW JERSEY</text>')
    outside, groups = 0, []
    for grid, count in d["grid_counts"].items():
        south, west, north, east = grid_box(grid)
        if east < lon0 or west > lon1 or north < lat0 or south > lat1:
            outside += count
            continue
        groups.append((count, grid, (south, west, north, east)))
    groups.sort(reverse=True)
    max_count = max((count for count, _, _ in groups), default=1)
    for count, grid, (south, west, north, east) in groups:
        cx, cy = x((west + east) / 2), y((south + north) / 2)
        radius = 5 + 6 * count / max_count
        parts.append(f'<circle class="station" cx="{cx:.1f}" cy="{cy:.1f}" r="{radius:.1f}">'
                     f'<title>{e(grid)} · {count} received packet{"s" if count != 1 else ""}</title>'
                     "</circle>")
    parts.append("</svg>")
    return "".join(parts), outside


def local(ts: str, d: dict) -> str:
    value = parse_ts(ts).astimezone(d["tz"])
    today = d["now"].astimezone(d["tz"]).date()
    return f"{value:%b %-d %H:%M}" if value.date() != today else f"{value:%H:%M:%S}"


def metric(value: float | None, suffix: str, digits: int = 1) -> str:
    return "–" if value is None else f"{value:.{digits}f}{suffix}"


def link(d: dict, **change) -> str:
    params = {"range": d["range"], "station": d["station"]}
    params.update(change)
    return "?" + urlencode({k: v for k, v in params.items() if v})


def render(d: dict, ingest: dict | None, db_path: str, db_bytes: int | None,
           shapes: dict | None = None, log_path: str = DEFAULT_LOG, *,
           map_html: str | None = None, heading: str = "RF dashboard",
           head_extra: str = "") -> str:
    """Build the page. The satellite dashboard passes its own map_html (already escaped),
    heading and head_extra (stylesheet and script tags); everything else is shared."""
    k = d["kpi"]
    tabs = "".join(
        f'<a class="tab{" on" if key == d["range"] else ""}" href="{e(link(d, range=key))}">'
        f'{label}</a>' for key, label in RANGES.items())
    maximum = max(d["hours"].values(), default=0) or 1
    busiest = max(d["hours"], key=d["hours"].get) if d["hours"] else None
    bars = "".join(
        f'<div title="{hour:02d}:00 · {d["hours"].get(hour, 0)}" '
        f'style="height:{100 * d["hours"].get(hour, 0) / maximum:.1f}%;'
        f'background:{"#1E3A8A" if hour == busiest else "#60A5FA"}"></div>'
        for hour in range(24))
    labels = "".join(f"<span>{hour:02d}</span>" if hour % 3 == 0 else "<span></span>"
                     for hour in range(24))
    station_rows = "".join(
        f'<tr><th scope="row"><a href="{e(link(d, station=s["station"]))}">'
        f'{e(s["station"])}</a></th><td class="right">{s["packets"]}</td>'
        f'<td>{local(s["last"], d)}</td><td class="right">{metric(s["avg_rssi"], " dBm")}</td>'
        f'<td class="right">{metric(s["avg_snr"], " dB")}</td>'
        f'<td class="right">{metric(s["farthest"], " km")}</td></tr>'
        for s in d["stations"]) or '<tr><td colspan="6" class="empty">No stations heard in this period.</td></tr>'
    packet_rows = "".join(
        f'<tr><td>{local(p["ts"], d)}</td><th scope="row">{e(p["station"])}</th>'
        f'<td>{e(p["packet_type"])}</td><td class="mono">{e(p["path"] or "–")}</td>'
        f'<td class="right">{metric(p["rssi_dbm"], " dBm")}</td>'
        f'<td class="right">{metric(p["snr_db"], " dB")}</td>'
        f'<td class="right">{metric(p["freq_offset_hz"], " Hz", 0)}</td>'
        f'<td class="right">{e(p["grid"] or "–")}</td>'
        f'<td class="right">{metric(p["reported_distance_km"], " km")}</td></tr>'
        for p in d["packets"]) or '<tr><td colspan="9" class="empty">No received packets in this period.</td></tr>'
    svg, outside = render_map(d, shapes)
    if map_html is not None:
        svg = map_html
    updated = ingest.get("updated_ts") if ingest else None
    if not updated:
        ingest_text = "Waiting for first log scan"
        ingest_style = "muted"
    elif d["now"] - parse_ts(updated) > STALE_AFTER:
        ingest_text = (f"No log scan since {e(local(updated, d))}: the collector has stopped. "
                       "Check journalctl -u marinewx-rf-dashboard")
        ingest_style = "warn"
    elif ingest["last_error"]:
        ingest_text = f'Log read error: {e(ingest["last_error"])}'
        ingest_style = "warn"
    else:
        ingest_text = (f'{ingest["parsed"]} records ingested · {ingest["parse_errors"]} '
                       f'malformed RX lines · last scan {e(local(updated, d))}')
        ingest_style = "good"
    size = "–" if db_bytes is None else (
        f"{db_bytes / 1024:.0f} KB" if db_bytes < 2**20 else f"{db_bytes / 2**20:.1f} MB")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>LoRa iGate {e(heading)}</title><style>{CSS}</style>{head_extra}</head>
<body><main>
<header><div><div class="eyebrow">CA2RXU LoRa APRS iGate · Received RF</div>
<h1>{e(heading)}</h1></div><div class="row"><nav class="tabs" aria-label="Period">{tabs}</nav>
<a class="reload" href="{e(link(d))}">Reload now</a></div></header>
<section class="kpis">
 <div class="card"><span>Received packets</span><strong>{k["packets"]}</strong><small>RX records in this period</small></div>
 <div class="card"><span>Stations heard</span><strong>{k["stations"]}</strong><small>unique callsigns</small></div>
 <div class="card"><span>Average RSSI</span><strong>{metric(k["avg_rssi"], " dBm")}</strong><small>lower absolute value is stronger</small></div>
 <div class="card"><span>Average SNR</span><strong>{metric(k["avg_snr"], " dB")}</strong><small>reported by the iGate</small></div>
 <div class="card"><span>Farthest reported</span><strong>{metric(k["farthest"], " km")}</strong><small>distance from the RX log</small></div>
</section>
<section class="panel"><div class="head wrap"><h2>Where packets were received</h2>
<small>One marker per 6-character Maidenhead grid square; stronger shading means more packets</small></div>
<div class="mapbox">{svg}<p class="note">Locations are rounded to Maidenhead grid squares before storage; exact coordinates and raw packet contents are not kept. Distances are the values reported in the iGate log.{f" {outside} packet(s) outside the map bounds." if outside else ""}</p></div></section>
<section class="row wrap stretch">
 <div class="panel grow"><div class="head"><h2>Stations heard</h2><small>{k["stations"]} callsigns</small></div>
 <div class="scroll"><table class="t"><thead><tr><th>Callsign</th><th class="right">Packets</th>
 <th>Last heard</th><th class="right">Avg RSSI</th><th class="right">Avg SNR</th>
 <th class="right">Farthest</th></tr></thead><tbody>{station_rows}</tbody></table></div></div>
 <div class="panel grow"><div class="head"><h2>Packets by hour</h2><small>local time</small></div>
 <div class="chart"><div class="axis"><span>{maximum}</span><span>0</span></div>
 <div class="plot"><div class="cols">{bars}</div><div class="labels">{labels}</div></div></div></div>
</section>
<section class="panel"><div class="head wrap"><h2>Recent received packets</h2>
<form method="get" class="row"><input type="hidden" name="range" value="{e(d["range"])}">
<label for="station">Callsign</label><input id="station" name="station" value="{e(d["station"])}"
placeholder="Any · * and ? ok"><button type="submit">Filter</button></form></div>
<div class="scroll"><table class="t wide"><thead><tr><th>Time</th><th>Callsign</th><th>Type</th>
<th>Path</th><th class="right">RSSI</th><th class="right">SNR</th><th class="right">Freq offset</th>
<th class="right">Grid</th><th class="right">Reported range</th></tr></thead>
<tbody>{packet_rows}</tbody></table></div></section>
<section class="panel"><h2>Collector status</h2><dl>
<dt>Log ingestion</dt><dd class="{ingest_style}">{ingest_text}</dd>
<dt>Log file</dt><dd class="mono">{e(log_path)}</dd>
<dt>Database</dt><dd class="mono">{e(db_path)} · {size}</dd>
<dt>History kept</dt><dd>{KEEP_DAYS} days</dd>
</dl></section>
<p class="muted foot">Times shown in {e(d["tz"].key)}. Updated {d["now"].astimezone(d["tz"]):%H:%M:%S};
page reloads every minute.</p>
</main></body></html>"""


def make_handler(db_path: str, tz: ZoneInfo, shapes: dict | None = None,
                 log_path: str = DEFAULT_LOG):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            if url.path != "/":
                self.send_error(404)
                return
            range_key, station = parse_query(url.query)
            try:
                body = self.page(range_key, station)
                status = 200
            except (OSError, sqlite3.Error, ValueError) as exc:
                body = (f"<!doctype html><title>Dashboard error</title><p>Couldn't read "
                        f"{e(db_path)}: {e(type(exc).__name__)}: {e(exc)}</p>")
                status = 500
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            self.end_headers()
            self.wfile.write(data)

        def page(self, range_key: str, station: str) -> str:
            d, ingest, size = read_page_data(db_path, range_key, station, tz)
            return render(d, ingest, db_path, size, shapes, log_path)

        def log_message(self, fmt, *args):
            pass

    return Handler


def parse_query(query: str) -> tuple[str, str]:
    """The page's two settings from the URL: period and callsign filter."""
    values = parse_qs(query)
    range_key = values.get("range", ["today"])[0]
    if range_key not in RANGES:
        range_key = "today"
    return range_key, values.get("station", [""])[0][:24]


def read_page_data(db_path: str, range_key: str, station: str,
                   tz: ZoneInfo) -> tuple[dict, dict | None, int | None]:
    """Everything a page shows, read from the database (read-only): (data, ingest state,
    database size in bytes). An empty page if the collector hasn't made the database yet."""
    if not Path(db_path).exists():
        return load_empty(range_key, station, tz), None, None
    db = open_db(db_path)
    try:
        d = load(db, range_key=range_key, station=station, tz=tz)
        ingest_row = db.execute("SELECT * FROM ingest_state WHERE id = 1").fetchone()
        ingest = dict(ingest_row) if ingest_row else None
    finally:
        db.close()
    size = sum(path.stat().st_size for path in Path(db_path).parent.glob(
        Path(db_path).name + "*") if path.is_file())
    return d, ingest, size


def load_empty(range_key: str, station: str, tz: ZoneInfo) -> dict:
    return {
        "range": range_key, "station": station, "now": datetime.now(timezone.utc), "tz": tz,
        "packets": [], "stations": [], "grid_counts": Counter(), "grid_stations": {},
        "hours": Counter(),
        "kpi": {"packets": 0, "stations": 0, "avg_rssi": None, "avg_snr": None,
                "farthest": None},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Local dashboard for received LoRa iGate RF.")
    parser.add_argument("--db", default=os.environ.get("MARINEWX_RF_DB", str(DEFAULT_DB)))
    parser.add_argument("--log", default=os.environ.get("MARINEWX_RF_LOG", DEFAULT_LOG))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("MARINEWX_RF_DASH_PORT", DEFAULT_PORT)))
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to listen on (default: local machine only)")
    args = parser.parse_args()
    tz = ZoneInfo(os.environ.get("MARINEWX_TZ", DEFAULT_TZ))
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("Warning: this dashboard has no login; non-local binding exposes received RF "
              "station data to anyone who can reach the port.", file=sys.stderr)
    shapes = load_shapes()
    thread = threading.Thread(target=ingest_forever, args=(args.db, args.log), daemon=True)
    thread.start()
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(args.db, tz, shapes, args.log))
    print(f"RF dashboard at http://{args.host}:{args.port}/; reading {args.log} "
          f"(Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


CSS = """
*{box-sizing:border-box}body{margin:0;background:#F3F5F8;color:#0F1B2D;font:15px/1.4 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1280px;margin:0 auto;padding:32px 24px 48px;display:flex;flex-direction:column;gap:24px}
a{color:#1D4ED8}h1{margin:0;font-size:30px;letter-spacing:-.01em}h2{margin:0;font-size:17px}
header{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:16px}
.eyebrow{font-size:13px;font-weight:600;color:#52606D;letter-spacing:.06em;text-transform:uppercase;margin-bottom:6px}
.row{display:flex;gap:12px;align-items:center}.wrap{flex-wrap:wrap}.muted,small,dt{color:#52606D}
.tabs{display:flex;gap:4px;background:#fff;border:1px solid #E3E8EF;border-radius:999px;padding:4px}
.tab{padding:8px 14px;border-radius:999px;color:#0F1B2D;text-decoration:none;font-size:14px}.tab.on{background:#0F1B2D;color:#fff;font-weight:600}
.reload{display:inline-flex;align-items:center;min-height:44px;padding:0 16px;border-radius:999px;background:#0F1B2D;color:#fff;text-decoration:none;font-size:14px;font-weight:600}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px}
.card,.panel{background:#fff;border:1px solid #E3E8EF;border-radius:12px;padding:18px 20px;display:flex;flex-direction:column;gap:10px}
.card span{font-size:13px;color:#52606D;font-weight:500}.card strong{font-size:34px;letter-spacing:-.02em}.card small{font-size:13px}
.panel{padding:20px}.grow{flex:1 1 420px;min-width:0}.stretch{align-items:stretch}
.head{display:flex;justify-content:space-between;align-items:center;gap:12px}
.scroll{overflow-x:auto}.t{width:100%;border-collapse:separate;border-spacing:0;font-size:14px}
.t.wide{min-width:960px}.t th,.t td{border-bottom:1px solid #E3E8EF;padding:10px 12px;text-align:left;vertical-align:top}
.t th.right,.t td.right{text-align:right}.t thead th{font-size:12px;font-weight:600;color:#52606D;text-transform:uppercase;letter-spacing:.04em;background:#F8FAFC}
.t tbody tr:last-child>*{border-bottom:none}.mono{font-family:ui-monospace,"JetBrains Mono",Menlo,monospace;font-size:13px}
.right{text-align:right}.empty{color:#52606D;text-align:center;padding:24px}
.mapbox{display:flex;flex-direction:column;gap:12px}.map{width:100%;max-height:520px;display:block;border:1px solid #E3E8EF;border-radius:10px}
.water{fill:#E8F1FB}.land{fill:#F7F5F0;stroke:#A8B3C2;stroke-width:1}.station{fill:#1D4ED8;fill-opacity:.72;stroke:#1E3A8A;stroke-width:1.5}
.map-label{font:700 16px system-ui,sans-serif;letter-spacing:2px;fill:#64748B;opacity:.72}
.note{margin:0;font-size:13px;color:#52606D;line-height:1.5;background:#F8FAFC;border:1px solid #E3E8EF;border-radius:10px;padding:14px 16px}
.chart{display:grid;grid-template-columns:28px minmax(0,1fr);gap:8px;height:220px}.axis{display:flex;flex-direction:column;justify-content:space-between;font-size:12px;color:#52606D;text-align:right;padding-bottom:22px}
.plot{display:flex;flex-direction:column;gap:6px;min-width:0}.cols,.labels{display:grid;grid-template-columns:repeat(24,minmax(0,1fr));gap:4px}
.cols{flex:1;align-items:end;border-bottom:1px solid #CBD2DC;background-image:linear-gradient(#EEF2F7 1px,transparent 1px);background-size:100% 20%}
.cols div{border-radius:3px 3px 0 0;min-height:1px}.labels{font-size:11px;color:#52606D;text-align:center}
form label{font-size:13px;color:#52606D}input[name=station]{font:inherit;font-size:14px;padding:8px 12px;border:1px solid #CBD2DC;border-radius:8px;width:180px;min-height:36px}
button{font:inherit;font-size:14px;padding:8px 14px;border:1px solid #0F1B2D;border-radius:8px;background:#0F1B2D;color:#fff;min-height:36px;cursor:pointer}
dl{margin:0;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px 16px;font-size:14px}dd{margin:0;font-weight:600;text-align:right}.good{color:#1D4ED8}.warn{color:#9A3412;font-weight:600}
.foot{margin:0;font-size:13px}
"""


if __name__ == "__main__":
    sys.exit(main())
