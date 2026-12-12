#!/usr/bin/env python3
"""
aprs_marinewx_lora.py - Send short NWS marine forecast bulletins over RF via a
LoRa APRS device (or any APRS TNC) that speaks KISS, over TCP or USB serial.

One APRS group bulletin per zone, e.g. (addressee BLN1MWX):
  :BLN2MWX  :SandyHk-Manasq SCA til 11A;GaleWtch fm Mon 1P. NW15-20G25 3-5ft

Usage:
  python3 aprs_marinewx_lora.py                                  # preview only, nothing sent
  python3 aprs_marinewx_lora.py --samples samples               # preview from saved NWS files
  APRS_CALLSIGN=YOURCALL-10 python3 aprs_marinewx_lora.py --send --kiss-tcp 192.168.1.50:8001
  APRS_CALLSIGN=YOURCALL-10 python3 aprs_marinewx_lora.py --send --kiss-serial /dev/ttyUSB0

Nothing is transmitted without --send, and --send requires a real callsign
(you must hold an amateur license to transmit). Serial needs `pip install pyserial`;
TCP needs nothing extra.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from aprs_marinewx_discord import USER_AGENT, ZONES, fetch_zone_text, parse_zone_forecast

APRS_MAX = 67  # max APRS message text length
TOCALL = "APZMWX"  # APZxxx = experimental software identifier
GROUP = "MWX"  # bulletin group name -> addressees BLN1MWX ... BLN5MWX

# Short zone names so there's room for the forecast in 67 chars.
SHORT = {
    "ANZ338": "NYHarbor",
    "ANZ450": "SandyHk-Manasq",
    "ANZ451": "Manasq-LtlEgg",
    "ANZ452": "LtlEgg-GrtEgg",
    "ANZ453": "GrtEgg-CapeMay",
}

# Official NWS event names (api.weather.gov "event") -> abbreviation.
# Warnings stay in capitals so they stand out on a radio's screen.
EVENTS = {
    "Hurricane Force Wind Warning": "HURR FORCE WND WRN",
    "Hurricane Force Wind Watch": "HurrFrcWndWtch",
    "Hurricane Warning": "HURRICANE WRN",
    "Hurricane Watch": "HurrWtch",
    "Tropical Storm Warning": "TROP STORM WRN",
    "Tropical Storm Watch": "TropStmWtch",
    "Storm Surge Warning": "SURGE WRN",
    "Storm Surge Watch": "SurgeWtch",
    "Extreme Wind Warning": "EXTREME WIND WRN",
    "Storm Warning": "STORM WRN",
    "Storm Watch": "StormWtch",
    "Gale Warning": "GALE WRN",
    "Gale Watch": "GaleWtch",
    "Special Marine Warning": "SPCL MARINE WRN",
    "Hazardous Seas Warning": "HAZ SEAS WRN",
    "Hazardous Seas Watch": "HazSeasWtch",
    "Heavy Freezing Spray Warning": "HVY FRZ SPRAY WRN",
    "Heavy Freezing Spray Watch": "HvyFrzSprayWtch",
    "Freezing Spray Advisory": "FrzSprayAdv",
    "Tsunami Warning": "TSUNAMI WRN",
    "Tsunami Watch": "TsunamiWtch",
    "Tsunami Advisory": "TsunamiAdv",
    "Small Craft Advisory": "SCA",
    "Brisk Wind Advisory": "BriskWndAdv",
    "Dense Fog Advisory": "FogAdv",
    "Dense Smoke Advisory": "SmokeAdv",
    "Low Water Advisory": "LowWaterAdv",
    "Marine Weather Statement": "MarineStmt",
}
ALERTS_URL = "https://api.weather.gov/alerts/active?zone={zones}"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


# ---- Hazards (NWS alerts API) ----------------------------------------------


def fetch_alerts(zones: list[str], timeout: int = 20) -> dict:
    req = urllib.request.Request(
        ALERTS_URL.format(zones=",".join(zones)),
        headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _when(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


def abbreviate_event(event: str) -> str:
    """Known events use the table; any other official name is shortened word by word,
    so an unfamiliar hazard is still named correctly rather than guessed."""
    if event in EVENTS:
        return EVENTS[event]
    words = event.replace("Warning", "WRN").replace("Watch", "Wtch") \
                 .replace("Advisory", "Adv").replace("Statement", "Stmt")
    return words.upper() if "WRN" in words else words.replace(" ", "")


def _rank(event: str) -> int:
    return 0 if "Warning" in event else 1 if "Watch" in event else 2 if "Advisory" in event else 3


def hazards_by_zone(alerts: dict, now: datetime) -> dict[str, list[dict]]:
    """{zone: [{event, onset, ends}, ...]}, most severe first. Drops anything that is
    not a real, current alert: tests, cancellations, and alerts that have ended."""
    out: dict[str, dict[str, dict]] = {}
    for feat in alerts.get("features", []):
        p = feat.get("properties", {})
        vtec = (p.get("parameters") or {}).get("VTEC") or []
        if p.get("status") != "Actual" or p.get("messageType") == "Cancel":
            continue
        if any(v[3:6] in ("CAN", "EXP") for v in vtec):
            continue
        hz = {"event": p["event"],
              "onset": _when(p.get("onset") or p.get("effective")),
              "ends": _when(p.get("ends"))}   # None = until further notice
        if hz["ends"] and hz["ends"] <= now:
            continue
        for ugc in (p.get("geocode") or {}).get("UGC", []):
            seen = out.setdefault(ugc, {})
            old = seen.get(hz["event"])        # same event twice: keep the earlier one
            if old is None or (hz["onset"] or now) < (old["onset"] or now):
                seen[hz["event"]] = hz
    return {z: sorted(v.values(), key=lambda h: (_rank(h["event"]), h["onset"] or now))
            for z, v in out.items()}


def short_time(dt: datetime, now: datetime) -> str:
    """'11A' today, 'Mon 1P' on another day, '1130A' when not on the hour (local time)."""
    hour = dt.hour % 12 or 12
    t = f"{hour}{dt.minute:02d}" if dt.minute else f"{hour}"
    t += "A" if dt.hour < 12 else "P"
    if dt.date() == now.astimezone(dt.tzinfo).date():
        return t
    return f"{WEEKDAYS[dt.weekday()]} {t}"


def format_hazard(hz: dict, now: datetime) -> str:
    name = abbreviate_event(hz["event"])
    if hz["onset"] and hz["onset"] > now:
        return f"{name} fm {short_time(hz['onset'], now)}"
    if hz["ends"]:
        return f"{name} til {short_time(hz['ends'], now)}"
    return name


# ---- Wind and seas (forecast text) -----------------------------------------

_DIRECTION = re.compile(r"\b(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW|Variable)\b")
_KT = re.compile(r"(gusts (?:up )?to )?(\d+)(?: to (\d+))? kt", re.I)
_FT = re.compile(r"(\d+)(?: to (\d+))? (?:ft|foot|feet)\b", re.I)
_SEAS = re.compile(r"(seas|waves)\b", re.I)


def wind_seas(text: str) -> list[str]:
    """
    Worst case for the period, e.g. 'NW winds 10 to 15 kt, increasing to 25 to 30 kt
    with gusts up to 40 kt. Seas 3 to 5 ft, building to 8 to 11 ft.' -> ['NW10-30G40', '3-11ft'].
    Returns ['see NWS'] when the text mentions wind or seas in a way it can't read.
    """
    sentences = [s.strip() for s in re.split(r"\.(?:\s+|$)", text) if s.strip()]
    sentences = [s for s in sentences if not s.lower().startswith("wave detail")]
    wind = [s for s in sentences if re.search(r"\bwinds?\b|\bkt\b", s, re.I) and not _SEAS.match(s)]
    seas = [s for s in sentences if _SEAS.match(s)]

    out, unsure = [], False
    if wind:
        first, top, gusts = None, 0, []
        for s in wind:
            for gust, a, b in _KT.findall(s):
                if gust:
                    gusts.append(int(b or a))
                else:
                    first = int(a) if first is None else first
                    top = max(top, int(b or a))
        d = _DIRECTION.search(wind[0])
        d = "VRB" if d is None or d.group(1) == "Variable" else d.group(1)
        if first is not None:
            out.append(f"{d}{first}" + (f"-{top}" if top != first else "")
                       + (f"G{max(gusts)}" if gusts else ""))
        elif re.search(r"light and variable", " ".join(wind), re.I):
            out.append("LtVrb")
        else:
            unsure = True
    if seas:
        nums = [(int(a), int(b or a)) for s in seas for a, b in _FT.findall(s)]
        if nums:
            lo, hi = nums[0][0], max(h for _, h in nums)
            out.append(f"{lo}-{hi}ft" if hi != lo else f"{lo}ft")
        else:
            unsure = True
    if unsure or not out:
        out.append("see NWS")
    return out


# ---- Build bulletin text ---------------------------------------------------


def bulletin_text(zone: str, fc: dict, hazards: list[dict] | None, now: datetime) -> str:
    """
    One line, at most 67 ASCII characters: zone, hazards (most severe first), wind/seas.
    hazards=None means the alerts lookup failed: say so instead of guessing from text.
    When it doesn't fit, whole items are dropped (seas, then wind, then the least severe
    hazards) so a number is never cut in half.
    """
    head = SHORT.get(zone, zone)
    if hazards is None:
        hz = ["Hazards:see NWS"] if fc["headlines"] else []
    else:
        hz = [format_hazard(h, now) for h in hazards]
    ws = wind_seas(fc["periods"][0][1]) if fc["periods"] else ["see NWS"]
    more = False

    def compose() -> str:
        parts = [head]
        if hz:
            parts.append(";".join(hz + (["more"] if more else [])) + ".")
        parts += ws
        return " ".join(parts).encode("ascii", "ignore").decode()

    text = compose()
    while len(text) > APRS_MAX:
        if ws:
            ws.pop()
        elif len(hz) > 1:
            hz.pop()
            more = True
        else:
            return text[: APRS_MAX - 1] + "~"
        text = compose()
    return text


def build_bulletins(fetch, alerts: dict | None, now: datetime) -> list[str]:
    """APRS info fields, one group bulletin per zone that parsed OK.
    alerts=None (lookup failed) puts 'Hazards:see NWS' where the forecast has headlines."""
    by_zone = hazards_by_zone(alerts, now) if alerts is not None else None
    out = []
    for n, (zone, _label) in enumerate(ZONES, start=1):
        try:
            fc = parse_zone_forecast(fetch(zone))
        except Exception as e:  # skip a bad zone rather than send garbage
            print(f"[{zone}] skipped: {type(e).__name__}: {e}", file=sys.stderr)
            continue
        if not fc["periods"]:
            print(f"[{zone}] skipped: no forecast periods parsed", file=sys.stderr)
            continue
        hazards = None if by_zone is None else by_zone.get(zone, [])
        addressee = f"BLN{n}{GROUP}".ljust(9)
        out.append(f":{addressee}:{bulletin_text(zone, fc, hazards, now)}")
    return out


# ---- AX.25 + KISS ----------------------------------------------------------


def ax25_address(call: str, last: bool) -> bytes:
    base, _, ssid = call.upper().partition("-")
    if not re.fullmatch(r"[A-Z0-9]{1,6}", base):
        raise ValueError(f"bad callsign: {call}")
    ssid_n = int(ssid or 0)
    if not 0 <= ssid_n <= 15:
        raise ValueError(f"bad SSID: {call}")
    return bytes(ord(c) << 1 for c in base.ljust(6)) + bytes(
        [0x60 | (ssid_n << 1) | (1 if last else 0)]
    )


def ax25_ui_frame(src: str, dest: str, path: list[str], info: str) -> bytes:
    calls = [dest, src, *path]
    addr = b"".join(ax25_address(c, i == len(calls) - 1) for i, c in enumerate(calls))
    return addr + b"\x03\xf0" + info.encode("ascii")  # UI frame, no layer 3


def kiss_frame(ax25: bytes) -> bytes:
    body = ax25.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc")
    return b"\xc0\x00" + body + b"\xc0"  # FEND, data on port 0, ..., FEND


def send_kiss(frames: list[bytes], tcp: str | None, serial_port: str | None,
              gap: float) -> None:
    if tcp:
        host, _, port = tcp.rpartition(":")
        with socket.create_connection((host, int(port)), timeout=10) as s:
            for i, f in enumerate(frames):
                s.sendall(f)
                if i < len(frames) - 1:
                    time.sleep(gap)
    else:
        import serial  # pip install pyserial

        with serial.Serial(serial_port, 115200, timeout=5) as s:
            for i, f in enumerate(frames):
                s.write(f)
                s.flush()
                if i < len(frames) - 1:
                    time.sleep(gap)


# ---- Main ------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="Send NWS marine bulletins over LoRa APRS (KISS).")
    ap.add_argument("--send", action="store_true", help="actually transmit (default: preview)")
    ap.add_argument("--kiss-tcp", metavar="HOST:PORT", help="KISS over TCP, e.g. 192.168.1.50:8001")
    ap.add_argument("--kiss-serial", metavar="PORT", help="KISS over USB serial, e.g. /dev/ttyUSB0")
    ap.add_argument("--path", default="", help="digipeater path, e.g. WIDE1-1 (default: none)")
    ap.add_argument("--gap", type=float, default=10.0,
                    help="seconds between packets so LoRa airtime isn't hogged (default 10)")
    ap.add_argument("--samples", metavar="DIR", help="read saved NWS files instead of fetching")
    args = ap.parse_args()

    if args.samples:
        # Offline: forecasts and alerts both come from the folder, and "now" is when the
        # alerts were saved, so the preview is the same every time.
        fetch = lambda z: (Path(args.samples) / f"{z.lower()}.txt").read_text()  # noqa: E731
        alerts_file = Path(args.samples) / "alerts.json"
        alerts = json.loads(alerts_file.read_text()) if alerts_file.exists() else None
        now = datetime.fromisoformat(alerts["updated"]) if alerts else datetime.now(timezone.utc)
    else:
        fetch = fetch_zone_text
        now = datetime.now(timezone.utc)
        try:
            alerts = fetch_alerts([z for z, _ in ZONES])
        except Exception as e:
            alerts = None
            print(f"NWS alerts lookup failed ({type(e).__name__}: {e}); "
                  "zones with headlines will say 'Hazards:see NWS'.", file=sys.stderr)

    bulletins = build_bulletins(fetch, alerts, now)
    if not bulletins:
        print("No zones parsed; nothing to send.", file=sys.stderr)
        return 1

    callsign = os.environ.get("APRS_CALLSIGN", "N0CALL")
    path = [p for p in args.path.split(",") if p]
    for b in bulletins:
        print(f"{callsign}>{TOCALL}{',' + ','.join(path) if path else ''}:{b}")

    if not args.send:
        print("\nPreview only. Add --send (and --kiss-tcp or --kiss-serial) to transmit.")
        return 0
    if callsign.upper().startswith("N0CALL"):
        print("Set APRS_CALLSIGN to your licensed callsign before transmitting.", file=sys.stderr)
        return 2
    if bool(args.kiss_tcp) == bool(args.kiss_serial):
        print("Give exactly one of --kiss-tcp or --kiss-serial.", file=sys.stderr)
        return 2

    frames = [kiss_frame(ax25_ui_frame(callsign, TOCALL, path, b)) for b in bulletins]
    send_kiss(frames, args.kiss_tcp, args.kiss_serial, args.gap)
    print(f"\nSent {len(frames)} bulletin(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
