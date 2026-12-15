#!/usr/bin/env python3
"""
aprs_marinewx_dashboard.py - a web page showing what the APRS bot has been doing.

It reads the bot's SQLite history (aprs_marinewx_db.py) read-only and serves one page:
requests and delivery numbers, a map of where requests come from (stations shown by
grid square, with distance from the bot), what was asked for, requests by hour, recent
conversations, stations, and the bot's health. The page reloads itself every minute,
or now with its Reload button. The station filter takes a callsign's start (KD2)
or wildcards: * for any characters, ? for one (*-9, K?2*).

It listens on 127.0.0.1 only, so nothing is open to the internet. From your own
computer, reach it through SSH:

  ssh -L 8080:localhost:8080 YOUR-LINODE      then open http://localhost:8080

Usage:
  python3 aprs_marinewx_dashboard.py                      # data/marinewx.db, port 8080
  python3 aprs_marinewx_dashboard.py --db other.db --port 8081
  MARINEWX_DB=... MARINEWX_TZ=America/New_York python3 aprs_marinewx_dashboard.py
  MARINEWX_BOT_GRID=FN20vr python3 aprs_marinewx_dashboard.py   # where the bot is

Standard library only. Active hazards come from NWS (cached 15 minutes); the rest
comes from the database.
"""

from __future__ import annotations

import argparse
import fnmatch
import html
import json
import math
import os
import sqlite3
import statistics
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

from aprs_marinewx_bot import ALIASES, DEFAULT_DB
from aprs_marinewx_discord import ZONES, fetch_alerts, hazards_by_zone
from aprs_marinewx_grid import distance_bearing, grid_box, grid_center, normalize, to_grid

DEFAULT_PORT = 8080
DEFAULT_TZ = "America/New_York"
RANGES = {"today": "Today", "7d": "7 days", "30d": "30 days"}
RECENT_LIMIT = 50
HAZARD_CACHE = 15 * 60
MAP_SHAPES = Path(__file__).resolve().parent / "map_shapes.json"
MAP_W = 620                      # SVG units; the map scales to its box
MAP_LABELS = 12                  # label at most this many grid squares
END = ' text-anchor="end"'
OTHER_RESULTS = [("haz", "All hazards", "HAZ"), ("help", "Help", "HELP, ?"),
                 ("unknown", "Not understood", "unknown command"),
                 ("limited", "Rate-limited", "over 6 in 5 min")]


# ---- Reading the database ------------------------------------------------------


def open_db(path: str) -> sqlite3.Connection:
    """Read-only: the dashboard can never change or lock the bot's history."""
    db = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def range_start(key: str, now: datetime, tz: ZoneInfo) -> datetime:
    local = now.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    days = {"today": 0, "7d": 6, "30d": 29}[key]
    return (midnight - timedelta(days=days)).astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def seconds(start: str, end: str) -> float:
    return (parse_ts(end) - parse_ts(start)).total_seconds()


def load(db: sqlite3.Connection, *, range_key: str = "today", station: str = "",
         never_acked: bool = False, now: datetime | None = None,
         tz: ZoneInfo = ZoneInfo(DEFAULT_TZ), bot_grid: str | None = None) -> dict:
    """Everything the page shows, as plain values (tested without a web server)."""
    now = now or datetime.now(timezone.utc)
    since = iso(range_start(range_key, now, tz))
    requests = db.execute("SELECT id, ts, station, text, result FROM messages "
                          "WHERE kind = 'request' AND ts >= ? ORDER BY id", (since,)).fetchall()
    replies = db.execute("SELECT id, ts, station, text, reply_to, status, sends, done_at "
                         "FROM messages WHERE kind = 'reply' AND ts >= ? ORDER BY id",
                         (since,)).fetchall()

    finished = [r for r in replies if r["status"] in ("acked", "rejected", "expired")]
    acked = [r for r in replies if r["status"] == "acked"]
    ack_times = [seconds(r["ts"], r["done_at"]) for r in acked if r["done_at"]]
    results = Counter(r["result"] for r in requests)

    by_request = defaultdict(list)
    for r in replies:
        if r["reply_to"] is not None:
            by_request[r["reply_to"]].append(r)
    bot_grid = normalize(bot_grid) if bot_grid else None
    rows = stations(requests, replies, latest_positions(db), bot_grid)
    placed = [r for r in rows if r["km"] is not None]

    return {
        "range": range_key, "station": station, "never_acked": never_acked,
        "now": now, "tz": tz, "bot_grid": bot_grid,
        "where": {
            "farthest": max(placed, key=lambda r: r["km"]) if placed else None,
            "median_km": statistics.median(r["km"] for r in placed) if placed else None,
            "sources": Counter(r["source"] for r in rows if r["grid"]),
            "unknown": sum(1 for r in rows if not r["grid"]),
        },
        "kpi": {
            "requests": len(requests),
            "stations": len({r["station"] for r in requests}),
            "acked": len(acked), "finished": len(finished),
            "median_ack": statistics.median(ack_times) if ack_times else None,
            "resent": sum(1 for r in replies if (r["sends"] or 1) > 1),
            "expired": sum(1 for r in replies if r["status"] == "expired"),
            "limited": results.get("limited", 0), "unknown": results.get("unknown", 0),
        },
        "asked": asked_for(results),
        "hours": Counter(parse_ts(r["ts"]).astimezone(tz).hour for r in requests),
        "conversations": conversations(requests, by_request, station, never_acked),
        "stations": rows,
        "health": health(db, since),
    }


def asked_for(results: Counter) -> list[dict]:
    rows = []
    for code, name in ZONES:
        aliases = [a for a in ALIASES[code] if not a.isdigit()][:2]
        rows.append({"name": name.replace(" → ", "–").replace(" Inlet", ""),
                     "sub": f"{code} · {', '.join(aliases)}", "n": results.get(code, 0),
                     "kind": "zone"})
    for key, name, sub in OTHER_RESULTS:
        if key in ("haz", "help") or results.get(key):
            rows.append({"name": name, "sub": sub, "n": results.get(key, 0),
                         "kind": "problem" if key in ("unknown", "limited") else "other"})
    return rows


def delivery(replies: list) -> tuple[str, str]:
    """(label, style) for the replies to one request."""
    if not replies:
        return "No reply", "muted"
    sends = max(r["sends"] or 1 for r in replies)
    more = f" · {sends} sends" if sends > 1 else ""
    statuses = {r["status"] for r in replies}
    if "expired" in statuses:
        return f"Never acked{more}", "bad"
    if "rejected" in statuses:
        return "Rejected", "bad"
    if "pending" in statuses:
        return f"Waiting{more}", "muted"
    return f"Acked{more}", "good"


def station_matches(station: str, pattern: str) -> bool:
    """No wildcards: the callsign starts with it (N0CALL matches N0CALL-5).
    With * (any characters) or ? (one): the whole callsign must match (*-9, K?2*).
    Case doesn't matter."""
    want = pattern.strip().upper()
    if not want:
        return True
    if "*" in want or "?" in want:
        return fnmatch.fnmatchcase(station.upper(), want.replace("[", "[[]"))
    return station.upper().startswith(want)


def conversations(requests, by_request, station: str, never_acked: bool) -> list[dict]:
    out = []
    for q in reversed(requests):
        if not station_matches(q["station"], station):
            continue
        reps = by_request.get(q["id"], [])
        if never_acked and not any(r["status"] == "expired" for r in reps):
            continue
        label, style = delivery(reps)
        times = [seconds(r["ts"], r["done_at"]) for r in reps
                 if r["status"] == "acked" and r["done_at"]]
        out.append({"ts": q["ts"], "station": q["station"], "text": q["text"],
                    "result": q["result"] or "", "replies": [r["text"] for r in reps],
                    "delivery": label, "style": style,
                    "ack": max(times) if times else None})
        if len(out) >= RECENT_LIMIT:
            break
    return out


def latest_positions(db: sqlite3.Connection) -> dict:
    """{station: {grid, source, ts}}: each station's latest grid square."""
    try:
        rows = db.execute("SELECT station, grid, source, ts FROM positions WHERE id IN "
                          "(SELECT max(id) FROM positions GROUP BY station)").fetchall()
    except sqlite3.OperationalError:                # history from before the positions table
        return {}
    return {r["station"]: dict(r) for r in rows}


def stations(requests, replies, positions: dict | None = None,
             bot_grid: str | None = None) -> list[dict]:
    positions = positions or {}
    asked, last = Counter(), {}
    for q in requests:
        asked[q["station"]] += 1
        last[q["station"]] = q["ts"]
    done, ok = Counter(), Counter()
    for r in replies:
        if r["status"] in ("acked", "rejected", "expired"):
            done[r["station"]] += 1
            ok[r["station"]] += r["status"] == "acked"
    out = []
    for s, n in asked.most_common():
        pos = positions.get(s) or {}
        grid = normalize(pos["grid"]) if pos.get("grid") else None
        km = way = None
        if grid and bot_grid:
            km, way = distance_bearing(*grid_center(bot_grid), *grid_center(grid))
        out.append({"station": s, "requests": n, "last": last[s],
                    "delivered": ok[s] / done[s] if done[s] else None,
                    "grid": grid, "source": pos.get("source"), "pos_ts": pos.get("ts"),
                    "km": km, "way": way})
    return out


def health(db: sqlite3.Connection, since: str) -> dict:
    def one(sql, args=()):
        try:
            return db.execute(sql, args).fetchone()
        except sqlite3.OperationalError:            # history from before the events table
            return None

    last = one("SELECT ts, kind, detail FROM events WHERE kind IN "
               "('start', 'connected', 'login', 'disconnected', 'stopped') "
               "ORDER BY id DESC LIMIT 1")
    login = one("SELECT ts, detail FROM events WHERE kind = 'login' ORDER BY id DESC LIMIT 1")
    starts = one("SELECT count(*) AS n FROM events WHERE kind = 'start' AND ts >= ?", (since,))
    nws = one("SELECT ts, kind, detail FROM events WHERE kind IN ('nws', 'nws_failed') "
              "ORDER BY id DESC LIMIT 1")
    reply = one("SELECT msgno FROM messages WHERE kind = 'reply' ORDER BY id DESC LIMIT 1")
    pending = one("SELECT count(*) AS n FROM messages WHERE kind = 'reply' "
                  "AND status = 'pending'")
    next_no = None
    if reply and str(reply["msgno"]).isdigit():
        next_no = int(reply["msgno"]) % 99999 + 1
    return {
        "last": dict(last) if last else None, "login": dict(login) if login else None,
        "starts": starts["n"] if starts else None, "nws": dict(nws) if nws else None,
        "next_msgno": next_no, "pending": pending["n"] if pending else 0,
    }


# ---- Active hazards from NWS (cached) ------------------------------------------


class Hazards:
    """'Gale Watch from Mon 1 PM' per zone, fetched at most every 15 minutes."""

    def __init__(self, fetch=lambda: fetch_alerts([z for z, _ in ZONES])):
        self.fetch, self.lock = fetch, threading.Lock()
        self.at, self.value = -HAZARD_CACHE, None
        self.zones: set = set()                       # zones with a hazard now

    def get(self, now: datetime, tz: ZoneInfo) -> list[str] | None:
        with self.lock:
            if time.monotonic() - self.at >= HAZARD_CACHE or self.value is None:
                try:
                    self.value = hazards_by_zone(self.fetch(), now)
                    self.at = time.monotonic()
                    self.zones = {z for z, hs in self.value.items() if hs}
                except Exception:
                    return None                       # say "unavailable", try next load
        return describe_hazards(self.value, now, tz)


def describe_hazards(hz: dict, now: datetime, tz: ZoneInfo) -> list[str]:
    groups: dict[str, list[str]] = {}
    for code, _ in ZONES:
        for h in hz.get(code, []):
            when = ""
            if h.get("onset") and h["onset"] > now:
                when = f" from {h['onset'].astimezone(tz):%a %-I %p}"
            elif h.get("ends"):
                when = f" until {h['ends'].astimezone(tz):%a %-I %p}"
            groups.setdefault(h["event"] + when, []).append(code)
    return [f"{text} · {', '.join(codes) if len(codes) < len(ZONES) else 'all 5 zones'}"
            for text, codes in groups.items()]


# ---- The page --------------------------------------------------------------------


def e(value) -> str:
    """Everything from the database came off the air: escape it, always."""
    return html.escape(str(value), quote=True)


def local(ts: str, d: dict, with_date: bool | None = None) -> str:
    t = parse_ts(ts).astimezone(d["tz"])
    if with_date is None:
        with_date = t.date() != d["now"].astimezone(d["tz"]).date()
    return f"{t:%b %-d %H:%M}" if with_date else f"{t:%H:%M:%S}"


def secs(s: float | None) -> str:
    if s is None:
        return "–"
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.1f} min"


def percent(share: float | None) -> str:
    return "–" if share is None else f"{100 * share:.0f}%"


def link(d: dict, **change) -> str:
    q = {"range": d["range"], "station": d["station"], "never": "1" if d["never_acked"] else ""}
    q.update(change)
    return "?" + urlencode({k: v for k, v in q.items() if v})


def load_shapes(path: Path = MAP_SHAPES) -> dict | None:
    """The coastline and zone outlines (built by tools/make_map_shapes.py)."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def render_map(d: dict, shapes: dict | None, hazard_zones=frozenset()) -> tuple[str, int]:
    """An SVG map: coastline, the five zones (orange where a hazard is in effect),
    the bot, and each station's grid square. Returns (svg, stations off the map)."""
    if not shapes:
        return '<p class="muted">Map outlines missing: run tools/make_map_shapes.py.</p>', 0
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
             'aria-label="Map of the coast from New York Harbor to Cape May with the marine '
             'zones, the bot, and the grid squares of stations that asked for forecasts">']
    parts += [f'<path class="land" d="{path(r)}"></path>' for r in shapes["land"]]
    for code, _ in ZONES:
        cls = "zone hz" if code in hazard_zones else "zone"
        for ring in shapes["zones"].get(code, []):
            parts.append(f'<path class="{cls}" d="{path(ring)}"><title>{code}</title></path>')

    for lat in range(math.ceil(lat0), math.floor(lat1) + 1):       # 4-character grid lines
        parts.append(f'<line class="gl" x1="0" y1="{y(lat):.1f}" x2="{MAP_W}" y2="{y(lat):.1f}"></line>')
    for lon in range(math.ceil(lon0 / 2) * 2, math.floor(lon1) + 1, 2):
        parts.append(f'<line class="gl" x1="{x(lon):.1f}" y1="0" x2="{x(lon):.1f}" y2="{height:.1f}"></line>')
    for lat in range(math.floor(lat0), math.floor(lat1) + 1):
        for lon in range(math.floor(lon0 / 2) * 2, math.floor(lon1) + 1, 2):
            gx, gy = max(x(lon), 0) + 8, max(y(lat + 1), 0) + 20
            if gx < MAP_W - 40 and gy < height - 8:
                parts.append(f'<text class="gt" x="{gx:.0f}" y="{gy:.0f}">{to_grid(lat + .5, lon + 1)[:4]}</text>')

    groups: dict[str, list] = defaultdict(list)                      # stations by square
    for st in d["stations"]:
        if st["grid"]:
            groups[st["grid"]].append(st)
    outside, drawn, taken = 0, [], []                # taken: label boxes, for zone names
    for grid, sts in groups.items():
        s_, w_, n_, e_ = grid_box(grid)
        if e_ < lon0 or w_ > lon1 or n_ < lat0 or s_ > lat1:
            outside += len(sts)
            continue
        drawn.append((sum(t["requests"] for t in sts), grid, sts, (s_, w_, n_, e_)))
    drawn.sort(key=lambda g: g[0], reverse=True)
    most = drawn[0][0] if drawn else 1

    bot = None
    if d["bot_grid"]:
        blat, blon = grid_center(d["bot_grid"])
        if lon0 <= blon <= lon1 and lat0 <= blat <= lat1:
            bot = (x(blon), y(blat))
    if bot:
        for _, _, _, (s_, w_, n_, e_) in drawn:
            parts.append(f'<line class="ray" x1="{bot[0]:.1f}" y1="{bot[1]:.1f}" '
                         f'x2="{x((w_ + e_) / 2):.1f}" y2="{y((s_ + n_) / 2):.1f}"></line>')
    for i, (total, grid, sts, (s_, w_, n_, e_)) in enumerate(drawn):
        x0, y0, x1, y1 = x(w_), y(n_), x(e_), y(s_)
        names = ", ".join(t["station"] for t in sts)
        parts.append(f'<rect class="sq" x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" '
                     f'height="{y1 - y0:.1f}" rx="2" fill-opacity="{0.3 + 0.55 * total / most:.2f}">'
                     f'<title>{e(grid)} · {e(names)} · {total} request{"s" if total != 1 else ""}</title></rect>')
        if i < MAP_LABELS:
            label = (f"{sts[0]['station']} · {total}" if len(sts) == 1
                     else f"{len(sts)} stations · {total}")
            right = x1 + 160 < MAP_W
            anchor = "" if right else END
            lx, ly, width = x1 + 6 if right else x0 - 6, (y0 + y1) / 2 + 5, 7.5 * len(label)
            taken.append((lx if right else lx - width, ly - 14, lx + width if right else lx, ly + 4))
            taken.append((x0, y0, x1, y1))
            parts.append(f'<text class="st" x="{lx:.0f}" y="{ly:.0f}"{anchor}>{e(label)}</text>')
    for code, _ in ZONES:                                # zone names, toward open water
        rings = shapes["zones"].get(code) or []
        if not rings:
            continue
        ring = max(rings, key=len)
        lons, lats = [p[0] for p in ring], [p[1] for p in ring]
        zx = x(min(lons) + 0.75 * (max(lons) - min(lons)))   # the coast is west: lean east
        zy = y((min(lats) + max(lats)) / 2)
        for _ in range(4):                                   # step down past station labels
            box = (zx - 30, zy - 13, zx + 30, zy + 3)
            if not any(a[0] < box[2] and box[0] < a[2] and a[1] < box[3] and box[1] < a[3]
                       for a in taken):
                break
            zy += 20
        parts.append(f'<text class="zt{" hz" if code in hazard_zones else ""}" x="{zx:.0f}" '
                     f'y="{zy:.0f}" text-anchor="middle">{code}</text>')
    if bot:
        left = bot[0] > MAP_W / 2
        anchor = END if left else ""
        parts.append(f'<circle class="bot-halo" cx="{bot[0]:.1f}" cy="{bot[1]:.1f}" r="13"></circle>'
                     f'<circle class="bot" cx="{bot[0]:.1f}" cy="{bot[1]:.1f}" r="7"></circle>'
                     f'<text class="bt" x="{bot[0] + (-16 if left else 16):.0f}" y="{bot[1] - 4:.0f}"'
                     f'{anchor}>Bot</text>'
                     f'<text class="st small" x="{bot[0] + (-16 if left else 16):.0f}" y="{bot[1] + 12:.0f}"'
                     f'{anchor}>{e(d["bot_grid"])}</text>')
    parts.append("</svg>")
    return "".join(parts), outside


def km(value: float | None) -> str:
    return "–" if value is None else f"{value:.0f} km"


def render(d: dict, hazards: list[str] | None, db_path: str, db_bytes: int | None,
           shapes: dict | None = None, hazard_zones=frozenset()) -> str:
    k, h, w = d["kpi"], d["health"], d["where"]
    pct = f"{100 * k['acked'] / k['finished']:.0f}%" if k["finished"] else "–"

    status_dot, status, status_sub = "#94A3B8", "No events yet", "restart the bot to record them"
    if h["last"]:
        kind = h["last"]["kind"]
        if kind in ("login", "connected", "start") and h["login"]:
            status_dot, status = "#1D4ED8", "Connected"
            status_sub = f"{e(h['login']['detail'])} · since {local(h['login']['ts'], d)}"
        elif kind == "disconnected":
            status_dot, status = "#C2410C", "Disconnected"
            status_sub = f"{e(h['last']['detail'])} · {local(h['last']['ts'], d)}"
        elif kind == "stopped":
            status_dot, status = "#C2410C", "Stopped"
            status_sub = local(h["last"]["ts"], d)
        else:
            status_dot, status, status_sub = "#94A3B8", "Starting", local(h["last"]["ts"], d)

    tabs = "".join(
        f'<a class="tab{" on" if key == d["range"] else ""}" href="{e(link(d, range=key))}">{label}</a>'
        for key, label in RANGES.items())

    top = max([r["n"] for r in d["asked"]] + [1])
    colors = {"zone": "#1D4ED8", "other": "#64748B", "problem": "#C2410C"}
    asked = "".join(
        f'<div class="bar-row"><div><b>{e(r["name"])}</b><small>{e(r["sub"])}</small></div>'
        f'<div class="track"><div style="width:{100 * r["n"] / top:.1f}%;background:{colors[r["kind"]]}"></div></div>'
        f'<span class="num">{r["n"]}</span></div>' for r in d["asked"])

    peak = max(d["hours"].values(), default=0)
    scale = max(peak, 1)
    busiest = max(d["hours"], key=d["hours"].get) if peak else None
    cols = "".join(
        f'<div title="{hr:02d}:00 · {d["hours"].get(hr, 0)}" style="height:{100 * d["hours"].get(hr, 0) / scale:.1f}%;'
        f'background:{"#1E3A8A" if hr == busiest else "#60A5FA"}"></div>' for hr in range(24))
    hour_labels = "".join(f"<span>{hr:02d}</span>" if hr % 3 == 0 else "<span></span>"
                          for hr in range(24))

    conv_rows = "".join(
        f'<tr><td class="num">{local(c["ts"], d)}</td><th scope="row">{e(c["station"])}</th>'
        f'<td class="mono">{e(c["text"])}</td>'
        f'<td{" class=warn" if c["result"] in ("unknown", "limited") else ""}>{e(c["result"])}</td>'
        f'<td class="mono reply">{"<br>".join(e(t) for t in c["replies"]) or "–"}</td>'
        f'<td><span class="chip {c["style"]}">{e(c["delivery"])}</span></td>'
        f'<td class="num right">{secs(c["ack"])}</td></tr>' for c in d["conversations"]
    ) or '<tr><td colspan="7" class="empty">No requests in this period.</td></tr>'

    def where(st):
        if not st["grid"]:
            return ('<td><div class="muted">No position yet</div></td>', '<td class="muted">–</td>')
        src = f'{e(st["source"])} · {local(st["pos_ts"], d)}'
        dist = f'{km(st["km"])} {e(st["way"])}' if st["km"] is not None else "–"
        return (f'<td><div class="mono">{e(st["grid"])}</div><small>{src}</small></td>',
                f'<td>{dist}</td>')

    station_rows = "".join(
        f'<tr><th scope="row">{e(s["station"])}</th>{"".join(where(s))}'
        f'<td class="right">{s["requests"]}</td><td class="right">{percent(s["delivered"])}</td>'
        f'<td class="right">{local(s["last"], d)}</td></tr>' for s in d["stations"]
    ) or '<tr><td colspan="6" class="empty">No stations in this period.</td></tr>'

    svg, outside = render_map(d, shapes, hazard_zones)
    far = w["farthest"]
    sources = " · ".join(f"{n} {e(src)}" for src, n in w["sources"].most_common()) or "none yet"
    credit = (' Some positions from <a href="https://aprs.fi/">aprs.fi</a>.'
              if w["sources"].get("aprs.fi") else "")
    off_map = f" {outside} outside the map." if outside else ""
    no_bot = ("" if d["bot_grid"] else
              ' Set MARINEWX_BOT_GRID (e.g. FN20vr) to show the bot and distances.')

    nws = "–"
    if h["nws"]:
        nws = local(h["nws"]["ts"], d)
        if h["nws"]["kind"] == "nws_failed":
            nws = f'<span class="warn">failed {nws}</span>'
    hz = ('<span class="muted">unavailable right now</span>' if hazards is None
          else "<br>".join(e(x) for x in hazards) or "none")
    size = "–" if db_bytes is None else (f"{db_bytes / 1024:.0f} KB" if db_bytes < 2**20
                                         else f"{db_bytes / 2**20:.1f} MB")
    never = d["never_acked"]

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Marine WX bot dashboard</title>
<style>{CSS}</style></head>
<body><main>
<header>
 <div><div class="eyebrow">APRS marine forecast bot · NY Harbor to Cape May</div>
 <h1>Message dashboard</h1></div>
 <div class="row">
  <div class="pill"><span class="dot" style="background:{status_dot}"></span><b>{status}</b><span class="muted">{status_sub}</span></div>
  <nav class="tabs" aria-label="Period">{tabs}</nav>
  <a class="reload" href="{e(link(d) or '?')}">Reload now</a>
 </div>
</header>

<section class="kpis">
 <div class="card"><span>Requests</span><strong>{k['requests']}</strong><small>from {k['stations']} station{'s' if k['stations'] != 1 else ''}</small></div>
 <div class="card"><span>Replies delivered</span><strong>{pct}</strong><small>{k['acked']} of {k['finished']} acked</small></div>
 <div class="card"><span>Median time to ack</span><strong>{secs(k['median_ack'])}</strong><small>{k['resent']} needed a resend</small></div>
 <div class="card{' alert' if k['expired'] else ''}"><span>Never acked</span><strong>{k['expired']}</strong><small>gave up after 3 sends</small></div>
 <div class="card"><span>Rate-limited</span><strong>{k['limited']}</strong><small>{k['unknown']} unknown command{'s' if k['unknown'] != 1 else ''}</small></div>
 <div class="card"><span>Farthest station</span><strong>{km(far['km']) if far else '–'}</strong><small>{f"{e(far['station'])} · {e(far['grid'])}" if far else 'no positions yet'}</small></div>
</section>

<section class="panel">
 <div class="head wrap"><h2>Where requests come from</h2><small>Stations shown by grid square (about 4 × 5 km){' · distances from the bot' if d['bot_grid'] else ''}</small></div>
 <div class="row wrap top">
  <figure class="mapbox">{svg}
   <figcaption><span><i class="k-bot"></i>The bot</span><span><i class="k-sq"></i>A station's grid square · darker = more requests</span>
   <span><i class="k-zone"></i>Marine zone</span><span><i class="k-hz"></i>Hazard in effect</span></figcaption>
  </figure>
  <div class="side">
   <div class="scroll"><table class="t mid">
    <thead><tr><th scope="col" style="width:20%">Station</th><th scope="col" style="width:24%">Grid</th>
    <th scope="col" style="width:18%">From the bot</th><th scope="col" style="width:12%" class="right">Requests</th>
    <th scope="col" style="width:12%" class="right">Delivered</th><th scope="col" style="width:14%" class="right">Last heard</th></tr></thead>
    <tbody>{station_rows}</tbody></table></div>
   <div class="minis">
    <div class="mini"><span>Median distance</span><b>{km(w['median_km'])}</b><small>{len([s for s in d['stations'] if s['km'] is not None])} stations with a position</small></div>
    <div class="mini"><span>Positions</span><b>{sources}</b><small>{w['unknown']} station{'s' if w['unknown'] != 1 else ''} unknown</small></div>
   </div>
   <p class="note">Positions come from the stations' own APRS beacons and are rounded to their grid square before they are stored, so the map shows the area, never the exact spot. A station that sends no position, such as a phone in internet mode, shows as "No position yet".{off_map}{credit}{no_bot}</p>
  </div>
 </div>
</section>

<section class="row wrap stretch">
 <div class="panel grow"><div class="head"><h2>What people asked for</h2><small>{k['requests']} requests</small></div>{asked}</div>
 <div class="panel grow2"><div class="head"><h2>Requests by hour</h2><small>local time{f' · busiest {busiest:02d}:00' if busiest is not None else ''}</small></div>
  <div class="chart"><div class="axis"><span>{scale}</span><span>0</span></div>
  <div class="plot"><div class="cols">{cols}</div><div class="labels">{hour_labels}</div></div></div></div>
</section>

<section class="panel">
 <div class="head wrap"><h2>Recent conversations</h2>
  <form method="get" class="row">
   <input type="hidden" name="range" value="{e(d['range'])}">
   <label for="station">Station</label>
   <input id="station" name="station" value="{e(d['station'])}" placeholder="Any · * and ? ok" title="Start of a callsign (KD2), or wildcards: * any characters, ? one character (*-9, K?2*)">
   <label class="check"><input type="checkbox" name="never" value="1"{' checked' if never else ''}> Never acked only</label>
   <button type="submit">Filter</button>
  </form></div>
 <div class="scroll"><table class="t wide">
  <thead><tr><th scope="col" style="width:9%">Time</th><th scope="col" style="width:11%">Station</th>
  <th scope="col" style="width:11%">They sent</th><th scope="col" style="width:9%">Answered as</th>
  <th scope="col" style="width:38%">Bot reply</th><th scope="col" style="width:14%">Delivery</th>
  <th scope="col" style="width:8%" class="right">Ack time</th></tr></thead>
  <tbody>{conv_rows}</tbody></table></div>
</section>

<section class="row wrap stretch">
 <div class="panel grow"><h2>Bot health</h2><dl>
  <dt>Bot location</dt><dd>{e(d['bot_grid']) if d['bot_grid'] else '–'}</dd>
  <dt>APRS-IS server</dt><dd>{e(h['login']['detail']) if h['login'] else '–'}</dd>
  <dt>Bot starts this period</dt><dd>{'–' if h['starts'] is None else h['starts']}</dd>
  <dt>Next message number</dt><dd class="mono">{h['next_msgno'] or '–'}</dd>
  <dt>Replies waiting for an ack</dt><dd>{h['pending']}</dd>
  <dt>Last NWS fetch</dt><dd>{nws}</dd>
  <dt>Active hazards</dt><dd class="warn">{hz}</dd>
  <dt>History database</dt><dd>{e(db_path)} · {size}</dd>
 </dl></div>
</section>
<p class="muted foot">Times are {e(d['tz'].key)}. Updated {d['now'].astimezone(d['tz']):%H:%M:%S}; reloads every minute.</p>
</main></body></html>"""


CSS = """
*{box-sizing:border-box}body{margin:0;background:#F3F5F8;color:#0F1B2D;font:15px/1.4 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1280px;margin:0 auto;padding:32px 24px 48px;display:flex;flex-direction:column;gap:24px}
a{color:#1D4ED8}h1{margin:0;font-size:30px;letter-spacing:-.01em}h2{margin:0;font-size:17px}
header{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:16px}
.eyebrow{font-size:13px;font-weight:600;color:#52606D;letter-spacing:.06em;text-transform:uppercase;margin-bottom:6px}
.row{display:flex;gap:12px;align-items:center}.wrap{flex-wrap:wrap}.muted,small,dt{color:#52606D}
.pill{display:flex;gap:8px;align-items:center;background:#fff;border:1px solid #E3E8EF;border-radius:999px;padding:8px 14px;font-size:14px}
.dot{width:10px;height:10px;border-radius:50%}
.reload{display:inline-flex;align-items:center;min-height:44px;padding:0 16px;border-radius:999px;background:#0F1B2D;color:#fff;text-decoration:none;font-size:14px;font-weight:600}.reload:hover{background:#1E293B;color:#fff}
.tabs{display:flex;gap:4px;background:#fff;border:1px solid #E3E8EF;border-radius:999px;padding:4px}
.tab{padding:8px 14px;border-radius:999px;color:#0F1B2D;text-decoration:none;font-size:14px}.tab.on{background:#0F1B2D;color:#fff;font-weight:600}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:16px}
.card,.panel{background:#fff;border:1px solid #E3E8EF;border-radius:12px;padding:18px 20px;display:flex;flex-direction:column;gap:6px}
.card span{font-size:13px;color:#52606D;font-weight:500}.card strong{font-size:34px;letter-spacing:-.02em}.card small{font-size:13px}
.card.alert{background:#FFF7ED;border-color:#FED7AA}.card.alert *{color:#9A3412}
.panel{gap:14px;padding:20px}.grow{flex:1 1 420px;min-width:0}.grow2{flex:1.3 1 520px;min-width:0}
.head{display:flex;justify-content:space-between;align-items:center;gap:12px}
.bar-row{display:grid;grid-template-columns:190px minmax(0,1fr) 36px;gap:12px;align-items:center;font-size:14px}
.bar-row small{display:block;font-size:12px}.track{height:14px;background:#EEF2F7;border-radius:4px;overflow:hidden}.track div{height:100%;border-radius:4px}
.num{font-variant-numeric:tabular-nums}.bar-row .num{text-align:right;font-weight:600}.right{text-align:right}
.chart{display:grid;grid-template-columns:28px minmax(0,1fr);gap:8px;height:220px}
.axis{display:flex;flex-direction:column;justify-content:space-between;font-size:12px;color:#52606D;text-align:right;padding-bottom:22px}
.plot{display:flex;flex-direction:column;gap:6px;min-width:0}
.cols,.labels{display:grid;grid-template-columns:repeat(24,minmax(0,1fr));gap:4px}
.cols{flex:1;align-items:end;border-bottom:1px solid #CBD2DC;background-image:linear-gradient(#EEF2F7 1px,transparent 1px);background-size:100% 20%}
.cols div{border-radius:3px 3px 0 0;min-height:1px}.labels{font-size:11px;color:#52606D;text-align:center}
form label{font-size:13px;color:#52606D}input[name=station]{font:inherit;font-size:14px;padding:8px 12px;border:1px solid #CBD2DC;border-radius:8px;width:180px;min-height:36px}
.check{display:flex;gap:6px;align-items:center;color:#0F1B2D}
button{font:inherit;font-size:14px;padding:8px 14px;border:1px solid #0F1B2D;border-radius:8px;background:#0F1B2D;color:#fff;min-height:36px;cursor:pointer}
.scroll{overflow-x:auto}.t{width:100%;border-collapse:separate;border-spacing:0;font-size:14px}.t.wide{min-width:900px}
.t th,.t td{border-bottom:1px solid #E3E8EF;padding:10px 12px;text-align:left;vertical-align:top}.t th.right,.t td.right{text-align:right}
.t thead th{font-size:12px;font-weight:600;color:#52606D;text-transform:uppercase;letter-spacing:.04em;background:#F8FAFC}
.t tbody tr:last-child>*{border-bottom:none}.mono{font-family:ui-monospace,"JetBrains Mono",Menlo,monospace;font-size:13px}.reply{color:#334155}
.chip{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.chip.good{background:#DBEAFE;color:#1E3A8A}.chip.bad{background:#FFEDD5;color:#9A3412}.chip.muted{background:#F1F5F9;color:#475569}
.warn{color:#9A3412;font-weight:600}.empty{color:#52606D;text-align:center;padding:24px}
dl{margin:0;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px 16px;font-size:14px}dd{margin:0;font-weight:600;text-align:right}
.foot{margin:0;font-size:13px}.top{align-items:flex-start;gap:24px}.stretch{align-items:stretch}
.mapbox{margin:0;flex:1 1 440px;max-width:580px;min-width:0;display:flex;flex-direction:column;gap:10px}
.map{width:100%;height:auto;display:block;border:1px solid #E3E8EF;border-radius:10px;background:#E8F1FB}
.map .land{fill:#F7F5F0;stroke:#B8C2CF;stroke-width:1}
.map .zone{fill:#93C5FD;fill-opacity:.12;stroke:#64748B;stroke-width:.8;stroke-opacity:.8}
.map .zone.hz{fill:#FDBA74;fill-opacity:.25;stroke:#C2410C}
.map .gl{stroke:#7B8794;stroke-width:1;stroke-dasharray:2 5}
.map text{font-family:inherit;paint-order:stroke;stroke:#fff;stroke-width:3px;stroke-linejoin:round}
.map .gt{font-size:14px;font-weight:600;fill:#7B8794}.map .zt{font-size:13px;font-weight:700;fill:#475569}.map .zt.hz{fill:#9A3412}
.map .ray{stroke:#1D4ED8;stroke-width:1;stroke-dasharray:3 4;stroke-opacity:.45}
.map .sq{fill:#1D4ED8;stroke:#1E3A8A;stroke-width:1.5}.map .st{font-size:13px;font-weight:600;fill:#0F1B2D}.map .small{font-size:12px;font-weight:400;fill:#52606D}
.map .bot{fill:#0F1B2D;stroke:#fff;stroke-width:2.5}.map .bot-halo{fill:#0F1B2D;fill-opacity:.12}.map .bt{font-size:14px;font-weight:700;fill:#0F1B2D}
figcaption{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:13px;color:#52606D}figcaption span{display:inline-flex;gap:8px;align-items:center}
figcaption i{display:inline-block;width:18px;height:12px;border-radius:2px}.k-bot{background:#0F1B2D;border-radius:50% !important;width:12px !important}
.k-sq{background:#1D4ED8;opacity:.75}.k-zone{background:#DBEAFE;border:1px solid #64748B}.k-hz{background:#FED7AA;border:1px solid #C2410C}
.side{flex:1 1 420px;min-width:0;display:flex;flex-direction:column;gap:16px}.t.mid{min-width:560px}
.minis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.mini{background:#F8FAFC;border:1px solid #E3E8EF;border-radius:10px;padding:14px 16px;display:flex;flex-direction:column;gap:4px;font-size:13px}
.mini span{color:#52606D}.mini b{font-size:15px}.mini small{font-size:12px}
.note{margin:0;font-size:13px;color:#52606D;line-height:1.5;background:#F8FAFC;border:1px solid #E3E8EF;border-radius:10px;padding:14px 16px}
"""


# ---- Web server ------------------------------------------------------------------


def make_handler(db_path: str, tz: ZoneInfo, hazards: Hazards, bot_grid: str | None = None,
                 shapes: dict | None = None, now=None):
    """now: optional clock (returns an aware datetime), so tests can pin the time."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            if url.path != "/":
                self.send_error(404)
                return
            q = parse_qs(url.query)
            range_key = q.get("range", ["today"])[0]
            if range_key not in RANGES:
                range_key = "today"
            station = q.get("station", [""])[0][:20]
            try:
                body = self.page(range_key, station, q.get("never", [""])[0] == "1")
                status = 200
            except Exception as ex:
                body = (f"<!doctype html><title>Dashboard error</title><p>Couldn't read "
                        f"{e(db_path)}: {e(type(ex).__name__)}: {e(ex)}</p>")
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

        def page(self, range_key, station, never):
            if not Path(db_path).exists():
                return (f"<!doctype html><title>No history yet</title><p>No bot history at "
                        f"{e(db_path)} yet. It appears once the bot has started.</p>")
            db = open_db(db_path)
            try:
                d = load(db, range_key=range_key, station=station, never_acked=never, tz=tz,
                         bot_grid=bot_grid, now=now() if now else None)
            finally:
                db.close()
            size = sum(p.stat().st_size for p in Path(db_path).parent.glob(Path(db_path).name + "*"))
            lines = hazards.get(d["now"], tz)
            return render(d, lines, db_path, size, shapes,
                          hazards.zones if lines is not None else frozenset())

        def log_message(self, fmt, *args):     # quiet: no line per page load
            pass

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="Web dashboard for the APRS marine forecast bot.")
    ap.add_argument("--db", default=os.environ.get("MARINEWX_DB", str(DEFAULT_DB)),
                    help="the bot's history database (default data/marinewx.db)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("MARINEWX_DASH_PORT", DEFAULT_PORT)))
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1: this machine only)")
    args = ap.parse_args()
    tz = ZoneInfo(os.environ.get("MARINEWX_TZ", DEFAULT_TZ))
    bot_grid = os.environ.get("MARINEWX_BOT_GRID", "").strip() or None
    if bot_grid and not normalize(bot_grid):
        print(f"MARINEWX_BOT_GRID={bot_grid!r} isn't a grid square (e.g. FN20vr); ignoring it.",
              file=sys.stderr)
        bot_grid = None
    shapes = load_shapes()
    if shapes is None:
        print(f"No map outlines at {MAP_SHAPES}; the map is left out.", file=sys.stderr)

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"Warning: listening on {args.host}. The dashboard has no login, so anyone who "
              "can reach this port can read the bot's history.", file=sys.stderr)
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(args.db, tz, Hazards(), bot_grid, shapes))
    print(f"Dashboard for {args.db} at http://{args.host}:{args.port}/ (Ctrl-C to stop)",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
