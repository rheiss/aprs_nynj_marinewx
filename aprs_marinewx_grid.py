"""
aprs_marinewx_grid.py - Maidenhead grid squares and distances (standard library only).

Station positions are kept only as 6-character grid squares (FN20vr, about 4 x 5 km
here), never as exact coordinates. These helpers turn a position into a grid square
and a grid square back into its box or its centre.
"""

from __future__ import annotations

import math
import re

_GRID = re.compile(r"^[A-R]{2}[0-9]{2}([a-x]{2})?$")
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def to_grid(lat: float, lon: float) -> str:
    """40.736, -74.172 -> 'FN20vr'. The 6-character square holding the point."""
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"not a position: {lat}, {lon}")
    x = min(lon + 180, 359.999999)
    y = min(lat + 90, 179.999999)
    return (chr(65 + int(x // 20)) + chr(65 + int(y // 10))
            + str(int(x % 20 // 2)) + str(int(y % 10))
            + chr(97 + int(x % 2 * 12)) + chr(97 + int(y % 1 * 24)))


def normalize(grid: str) -> str | None:
    """'fn20VR' -> 'FN20vr'; None if it isn't a 4- or 6-character grid square."""
    g = grid.strip()
    g = g[:2].upper() + g[2:4] + g[4:6].lower()
    return g if _GRID.match(g) else None


def grid_box(grid: str) -> tuple[float, float, float, float]:
    """'FN20vr' -> (south, west, north, east) in degrees. 4 characters work too."""
    g = normalize(grid)
    if g is None:
        raise ValueError(f"not a grid square: {grid!r}")
    lon = (ord(g[0]) - 65) * 20 + int(g[2]) * 2 - 180
    lat = (ord(g[1]) - 65) * 10 + int(g[3]) - 90
    if len(g) == 4:
        return lat, lon, lat + 1, lon + 2
    lon += (ord(g[4]) - 97) / 12
    lat += (ord(g[5]) - 97) / 24
    return lat, lon, lat + 1 / 24, lon + 1 / 12


def grid_center(grid: str) -> tuple[float, float]:
    s, w, n, e = grid_box(grid)
    return (s + n) / 2, (w + e) / 2


def distance_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, str]:
    """Great-circle km from point 1 to point 2, and the compass direction (16 points)."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    c = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    km = 6371.0 * math.acos(max(-1.0, min(1.0, c)))
    deg = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                  math.cos(p1) * math.sin(p2)
                                  - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return km, COMPASS[int((deg % 360 + 11.25) // 22.5) % 16]
