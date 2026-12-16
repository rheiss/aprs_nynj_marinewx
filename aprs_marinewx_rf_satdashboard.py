#!/usr/bin/env python3
"""The iGate RF dashboard with a satellite map (Esri or USGS imagery, chosen on the page).

The same page as aprs_marinewx_rf_dashboard.py, except the map: a Leaflet map whose
background pictures the visitor's browser loads from Esri or USGS. This is the one
dashboard that uses JavaScript and outside servers. Leaflet itself is served from
static/leaflet/ (a checked copy), so the only outside requests are the map pictures.

It only reads the RF database. The collector runs in aprs_marinewx_rf_dashboard.py,
so keep that service running; this one never writes, and never starts a second collector.
Like the other dashboards it has no login, so it binds 127.0.0.1 by default.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from aprs_marinewx_grid import grid_box, grid_center, normalize
from aprs_marinewx_rf_dashboard import (DEFAULT_DB, DEFAULT_LOG, DEFAULT_TZ, ROOT, e,
                                        load_shapes, parse_query, read_page_data, render,
                                        render_map)

DEFAULT_PORT = 8082
STATIC = ROOT / "static"
TOP_STATIONS = 5          # callsigns listed per grid square on the map
# Exact paths the page may load from this server; nothing else under static/ is served.
STATIC_FILES = {
    "/static/leaflet/leaflet.js": ("leaflet/leaflet.js", "text/javascript; charset=utf-8"),
    "/static/leaflet/leaflet.css": ("leaflet/leaflet.css", "text/css; charset=utf-8"),
    "/static/leaflet/images/layers.png": ("leaflet/images/layers.png", "image/png"),
    "/static/leaflet/images/layers-2x.png": ("leaflet/images/layers-2x.png", "image/png"),
    "/static/rf_satmap.js": ("rf_satmap.js", "text/javascript; charset=utf-8"),
}
TILE_HOSTS = ("https://server.arcgisonline.com", "https://basemap.nationalmap.gov")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
       f"img-src 'self' data: {' '.join(TILE_HOSTS)}; form-action 'self'; "
       "base-uri 'none'; frame-ancestors 'none'")

HEAD = """<link rel="stylesheet" href="/static/leaflet/leaflet.css">
<script src="/static/leaflet/leaflet.js" defer></script>
<script src="/static/rf_satmap.js" defer></script>
<style>
.satmap{height:560px;border:1px solid #E3E8EF;border-radius:10px;background:#0F1B2D}
.satmap .leaflet-tooltip{font:12px/1.4 ui-monospace,"JetBrains Mono",Menlo,monospace}
.satmap .zone-label{background:rgba(15,27,45,.7);color:#E0F7FF;border:none;box-shadow:none;font-weight:600}
.satmap .zone-label:before{display:none}
.satmap .legend{background:rgba(15,27,45,.85);color:#fff;padding:8px 10px;border-radius:8px;font-size:12px;line-height:1.6}
.satmap .legend i{display:inline-block;width:12px;height:12px;border-radius:2px;margin-right:6px;vertical-align:-1px}
</style>"""


def json_for_html(value) -> str:
    """JSON that is safe inside a <script type="application/json"> block: no <, > or &
    can close the block early, whatever came off the air."""
    return (json.dumps(value, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def map_data(d: dict, shapes: dict | None, igate_grid: str | None) -> dict:
    """What the map script draws: grid-square boxes (never exact positions), the marine
    zone outlines and, if set, the iGate's own grid square."""
    squares = []
    for grid, count in sorted(d["grid_counts"].items(), key=lambda item: -item[1]):
        try:
            south, west, north, east = grid_box(grid)
        except ValueError:
            continue
        top = d.get("grid_stations", {}).get(grid)
        squares.append({
            "grid": grid, "count": count,
            "box": [[south, west], [north, east]],
            "stations": [[call, n] for call, n in top.most_common(TOP_STATIONS)] if top else [],
            "more": max(0, len(top) - TOP_STATIONS) if top else 0,
        })
    igate = None
    if igate_grid:
        igate = {"grid": igate_grid, "at": list(grid_center(igate_grid))}
    return {
        "squares": squares,
        "zones": shapes["zones"] if shapes else {},
        "box": shapes["box"] if shapes else [-75.3, 38.75, -73.6, 40.95],
        "igate": igate,
    }


def render_sat(d: dict, ingest: dict | None, db_path: str, db_bytes: int | None,
               shapes: dict | None = None, log_path: str = DEFAULT_LOG,
               igate_grid: str | None = None) -> str:
    """The shared RF page with the satellite map in place of the drawn one. Without
    JavaScript the drawn map shows instead (noscript)."""
    svg, _ = render_map(d, shapes)
    map_html = (
        '<div id="satmap" class="satmap" role="img" aria-label="Satellite map of received '
        'stations by Maidenhead grid square"></div>'
        f'<script type="application/json" id="rf-map-data">'
        f'{json_for_html(map_data(d, shapes, igate_grid))}</script>'
        f"<noscript>{svg}</noscript>"
        '<p class="note">Map imagery: Esri World Imagery (Esri, Maxar, Earthstar Geographics '
        "and the GIS User Community) or USGS The National Map; pick one with the button at "
        "the top right of the map. Your browser loads the map pictures straight from Esri or "
        "USGS; nothing else on this page leaves this server.</p>")
    return render(d, ingest, db_path, db_bytes, shapes, log_path, map_html=map_html,
                  heading="RF dashboard · satellite", head_extra=HEAD)


def make_handler(db_path: str, tz: ZoneInfo, shapes: dict | None = None,
                 log_path: str = DEFAULT_LOG, igate_grid: str | None = None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            if url.path in STATIC_FILES:
                self.static(*STATIC_FILES[url.path])
                return
            if url.path != "/":
                self.send_error(404)
                return
            range_key, station = parse_query(url.query)
            try:
                d, ingest, size = read_page_data(db_path, range_key, station, tz)
                body = render_sat(d, ingest, db_path, size, shapes, log_path, igate_grid)
                status = 200
            except (OSError, sqlite3.Error, ValueError) as exc:
                body = (f"<!doctype html><title>Dashboard error</title><p>Couldn't read "
                        f"{e(db_path)}: {e(type(exc).__name__)}: {e(exc)}</p>")
                status = 500
            self.reply(status, "text/html; charset=utf-8", body.encode(), "no-store")

        def static(self, name: str, content_type: str):
            try:
                data = (STATIC / name).read_bytes()
            except OSError:
                self.send_error(404)
                return
            self.reply(200, content_type, data, "max-age=86400")

        def reply(self, status: int, content_type: str, data: bytes, cache: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            pass

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(
        description="RF dashboard with a satellite map. Reads the database that "
                    "aprs_marinewx_rf_dashboard.py collects; run that too.")
    parser.add_argument("--db", default=os.environ.get("MARINEWX_RF_DB", str(DEFAULT_DB)))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("MARINEWX_RF_SAT_PORT", DEFAULT_PORT)))
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to listen on (default: local machine only)")
    args = parser.parse_args()
    tz = ZoneInfo(os.environ.get("MARINEWX_TZ", DEFAULT_TZ))
    log_path = os.environ.get("MARINEWX_RF_LOG", DEFAULT_LOG)
    igate_grid = os.environ.get("MARINEWX_RF_IGATE_GRID", "").strip() or None
    if igate_grid:
        if not normalize(igate_grid):
            print(f"MARINEWX_RF_IGATE_GRID isn't a grid square: {igate_grid!r}", file=sys.stderr)
            return 2
        igate_grid = normalize(igate_grid)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("Warning: this dashboard has no login; non-local binding exposes received RF "
              "station data to anyone who can reach the port.", file=sys.stderr)
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(args.db, tz, load_shapes(), log_path, igate_grid))
    print(f"RF satellite dashboard at http://{args.host}:{args.port}/; reading {args.db} "
          f"(Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
