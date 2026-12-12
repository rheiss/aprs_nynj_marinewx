#!/usr/bin/env python3
"""
aprs_marinewx_lora.py - Send short NWS marine forecast bulletins over RF via a
LoRa APRS device (or any APRS TNC) that speaks KISS, over TCP or USB serial.

One APRS group bulletin per zone, e.g. (addressee BLN1MWX):
  :BLN1MWX  :SandyHk-Manasq SCA til 11A;GaleWtch Mon. NW15-20G25 3-5ft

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
import os
import re
import socket
import sys
import time
from pathlib import Path

from aprs_marinewx_discord import ZONES, fetch_zone_text, parse_zone_forecast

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

# Headline type -> abbreviation. Checked in order; warnings first.
HAZARDS = [
    ("hurricane force wind warning", "HURR FORCE WRN"),
    ("storm warning", "STORM WRN"),
    ("gale warning", "GALE WRN"),
    ("special marine warning", "SPCL MARINE WRN"),
    ("hazardous seas warning", "HAZ SEAS WRN"),
    ("small craft advisory", "SCA"),
    ("dense fog advisory", "FogAdv"),
    ("gale watch", "GaleWtch"),
    ("storm watch", "StormWtch"),
]
DAYS = {d: d[:3].title() for d in
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}


# ---- Build bulletin text ---------------------------------------------------


def abbreviate_headline(h: str) -> str:
    low = h.lower()
    name = next((abbr for key, abbr in HAZARDS if key in low), None)
    if name is None:
        return "NWS Hdln"  # unknown type: still flag that something is in effect
    if m := re.search(r"until (\d{1,2}) (am|pm)", low):
        return f"{name} til {m.group(1)}{m.group(2)[0].upper()}"
    if m := re.search(r"from (\w+)", low):
        return f"{name} {DAYS.get(m.group(1), m.group(1)[:3].title())}"
    return name


def wind_seas(text: str) -> str:
    """'NW winds 15 to 20 kt with gusts up to 25 kt ... Seas 3 to 5 ft' -> 'NW15-20G25 3-5ft'."""
    out = []
    w = re.search(r"\b([NSEW]{1,3}|Variable) winds (\d+)(?: to (\d+))? kt"
                  r"(?: with gusts up to (\d+) kt)?", text)
    if w:
        d = "VRB" if w.group(1) == "Variable" else w.group(1)
        out.append(d + w.group(2) + (f"-{w.group(3)}" if w.group(3) else "")
                   + (f"G{w.group(4)}" if w.group(4) else ""))
    s = re.search(r"\b(?:Seas|Waves) (?:around )?(\d+)(?: to (\d+))? (?:ft|foot)", text)
    if s:
        out.append(s.group(1) + (f"-{s.group(2)}" if s.group(2) else "") + "ft")
    return " ".join(out)


def bulletin_text(zone: str, fc: dict) -> str:
    parts = [SHORT.get(zone, zone)]
    if fc["headlines"]:
        parts.append(";".join(abbreviate_headline(h) for h in fc["headlines"]) + ".")
    if fc["periods"]:
        parts.append(wind_seas(fc["periods"][0][1]))
    text = " ".join(p for p in parts if p).encode("ascii", "ignore").decode()
    # Hazards come before wind/seas, so trimming the end never drops a warning.
    return text if len(text) <= APRS_MAX else text[: APRS_MAX - 1] + "~"


def build_bulletins(fetch) -> list[str]:
    """APRS info fields, one group bulletin per zone that parsed OK."""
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
        addressee = f"BLN{n}{GROUP}".ljust(9)
        out.append(f":{addressee}:{bulletin_text(zone, fc)}")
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
        fetch = lambda z: (Path(args.samples) / f"{z.lower()}.txt").read_text()  # noqa: E731
    else:
        fetch = fetch_zone_text

    bulletins = build_bulletins(fetch)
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
