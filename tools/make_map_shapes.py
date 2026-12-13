#!/usr/bin/env python3
"""
make_map_shapes.py - build map_shapes.json, the outlines the dashboard map draws.

  land   Natural Earth 1:10m land (public domain), clipped to the map's box
  zones  the five NWS marine zones' real shapes, from api.weather.gov (public domain)

Both are simplified to about a pixel at the dashboard's map size, so the file stays
small and the dashboard never fetches shapes while it runs. Run this again only if
the map's box or the zones change:

  python3 tools/make_map_shapes.py                       # downloads both
  python3 tools/make_map_shapes.py --land ne_10m_land.geojson

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from aprs_marinewx_discord import ZONES  # noqa: E402

BOX = (-75.3, 38.75, -73.6, 40.95)          # lon0, lat0, lon1, lat1
TOLERANCE = 0.002                            # degrees, about 1 px on the dashboard map
LAND_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/"
            "geojson/ne_10m_land.geojson")
ZONE_URL = "https://api.weather.gov/zones/coastal/{zone}"
OUT = ROOT / "map_shapes.json"


def get_json(url: str) -> dict:
    agent = os.environ.get("NWS_USER_AGENT", "aprs_nynj_marinewx map shapes")
    req = urllib.request.Request(url, headers={"User-Agent": agent,
                                               "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def rings(geometry: dict) -> list[list[list[float]]]:
    """Outer rings of a Polygon or MultiPolygon (holes are small lakes: dropped)."""
    if geometry["type"] == "Polygon":
        return [geometry["coordinates"][0]]
    if geometry["type"] == "MultiPolygon":
        return [poly[0] for poly in geometry["coordinates"]]
    return []


def clip(ring: list, box=BOX) -> list:
    """Sutherland-Hodgman: the part of a ring inside the box."""
    lon0, lat0, lon1, lat1 = box
    edges = [(lambda p: p[0] >= lon0, lambda a, b: cut_x(a, b, lon0)),
             (lambda p: p[0] <= lon1, lambda a, b: cut_x(a, b, lon1)),
             (lambda p: p[1] >= lat0, lambda a, b: cut_y(a, b, lat0)),
             (lambda p: p[1] <= lat1, lambda a, b: cut_y(a, b, lat1))]
    pts = ring[:-1] if ring and ring[0] == ring[-1] else ring
    for inside, cut in edges:
        out = []
        for i, cur in enumerate(pts):
            prev = pts[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(cut(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(cut(prev, cur))
        pts = out
        if not pts:
            break
    return pts


def cut_x(a, b, x):
    t = (x - a[0]) / (b[0] - a[0])
    return [x, a[1] + t * (b[1] - a[1])]


def cut_y(a, b, y):
    t = (y - a[1]) / (b[1] - a[1])
    return [a[0] + t * (b[0] - a[0]), y]


def simplify(pts: list, tol: float = TOLERANCE) -> list:
    """Douglas-Peucker, without recursion (rings can be long)."""
    if len(pts) < 4:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = pts[a][:2], pts[b][:2]
        dx, dy = x2 - x1, y2 - y1
        norm = (dx * dx + dy * dy) ** 0.5 or 1e-12
        far, far_d = None, tol
        for i in range(a + 1, b):
            d = abs(dy * pts[i][0] - dx * pts[i][1] + x2 * y1 - y2 * x1) / norm
            if d > far_d:
                far, far_d = i, d
        if far is not None:
            keep[far] = True
            stack += [(a, far), (far, b)]
    return [p for p, k in zip(pts, keep) if k]


def shape(geometry: dict) -> list:
    out = []
    for ring in rings(geometry):
        pts = simplify(clip(ring))
        if len(pts) >= 3:
            out.append([[round(x, 4), round(y, 4)] for x, y in (p[:2] for p in pts)])
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--land", help="a local copy of ne_10m_land.geojson (else downloaded)")
    args = ap.parse_args()

    land_src = json.loads(Path(args.land).read_text()) if args.land else get_json(LAND_URL)
    land = [r for f in land_src["features"] for r in shape(f["geometry"])]
    zones = {}
    for code, _ in ZONES:
        zones[code] = shape(get_json(ZONE_URL.format(zone=code))["geometry"])
        print(f"{code}: {sum(len(r) for r in zones[code])} points")
    print(f"land: {len(land)} rings, {sum(len(r) for r in land)} points")

    OUT.write_text(json.dumps({
        "box": BOX,
        "sources": {"land": "Natural Earth 1:10m land (public domain)",
                    "zones": "NWS marine zones, api.weather.gov (public domain)"},
        "land": land, "zones": zones,
    }, separators=(",", ":")) + "\n")
    print(f"wrote {OUT.name}, {OUT.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
