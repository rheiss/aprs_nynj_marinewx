#!/usr/bin/env python3
"""
aprs_marinewx_discord.py - Post NWS coastal marine forecasts (NY Harbor -> Cape May)
to a Discord channel via webhook.

Source: NWS zone text forecasts on tgftp.nws.noaa.gov
  ANZ338  New York Harbor                      (NWS New York / Upton)
  ANZ450  Sandy Hook to Manasquan Inlet        (NWS Mount Holly)
  ANZ451  Manasquan Inlet to Little Egg Inlet  (NWS Mount Holly)
  ANZ452  Little Egg Inlet to Great Egg Inlet  (NWS Mount Holly)
  ANZ453  Great Egg Inlet to Cape May          (NWS Mount Holly)

Usage:
  export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
  export NWS_USER_AGENT="nj-lora-aprs-marine-wx (YOURCALL, you@example.com)"
  python3 aprs_marinewx_discord.py              # fetch + post
  python3 aprs_marinewx_discord.py --dry-run    # fetch + print, don't post
  python3 aprs_marinewx_discord.py --periods 3  # include 3 forecast periods

Cron example (6:15 AM daily, after the ~4 AM CWF issuance):
  15 6 * * * DISCORD_WEBHOOK_URL=... /usr/bin/python3 /home/pi/aprs_marinewx_discord.py

No third-party packages required (Python 3.8+).
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

# ---- Configuration ---------------------------------------------------------

# Ordered north -> south. (zone id, short label shown in Discord)
ZONES = [
    ("ANZ338", "New York Harbor"),
    ("ANZ450", "Sandy Hook → Manasquan Inlet"),
    ("ANZ451", "Manasquan Inlet → Little Egg Inlet"),
    ("ANZ452", "Little Egg Inlet → Great Egg Inlet"),
    ("ANZ453", "Great Egg Inlet → Cape May"),
]

ZONE_URL = "https://tgftp.nws.noaa.gov/data/forecasts/marine/coastal/an/{zone}.txt"
ZONE_PAGE = "https://forecast.weather.gov/shmrn.php?mz={zone}"

# NWS asks for an identifying User-Agent: set NWS_USER_AGENT to your call / contact.
USER_AGENT = os.environ.get("NWS_USER_AGENT", "nj-lora-aprs-marine-wx (N0CALL, you@example.com)")

FOOTER = "Unofficial relay of NWS forecasts. Check weather.gov/marine before heading out."

# Embed colors
COLOR_WARNING = 0xE53935   # gale / storm / hurricane force / special marine warning
COLOR_ADVISORY = 0xFB8C00  # small craft advisory, dense fog, watches
COLOR_NORMAL = 0x1E88E5    # nothing in effect
COLOR_ERROR = 0x757575     # fetch/parse problem

# ---- Fetch -----------------------------------------------------------------


def fetch_zone_text(zone: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        ZONE_URL.format(zone=zone.lower()),
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ---- Parse -----------------------------------------------------------------

_ZONE_LINE = re.compile(r"^ANZ\d{3}")
_ISSUE_LINE = re.compile(r"^\d{3,4} (AM|PM) [A-Z]{3,4} \w{3} \w{3} \d{1,2} \d{4}$")
_PERIOD_LINE = re.compile(r"^\.([A-Z][A-Z .']*?)\.\.\.(.*)$")
_EXPIRES = re.compile(r"Expires:(\d{12})")


def parse_zone_forecast(raw: str) -> dict:
    """
    Turn a tgftp zone file into:
      {zone_name, issued, expires (datetime|None), headlines[], periods[(name, text)]}
    """
    lines = [ln.rstrip() for ln in raw.replace("\r", "").split("\n")]

    expires = None
    m = _EXPIRES.search(raw)
    if m:
        expires = datetime.strptime(m.group(1), "%Y%m%d%H%M").replace(tzinfo=timezone.utc)

    # Find the zone block (the "ANZxxx-ddhhmm-" UGC line)
    start = next((i for i, ln in enumerate(lines) if _ZONE_LINE.match(ln)), None)
    if start is None:
        raise ValueError("no ANZ zone block found")

    i = start + 1
    # Zone name lines run until the issuance time line
    name_parts = []
    while i < len(lines) and not _ISSUE_LINE.match(lines[i].strip()):
        if lines[i].strip():
            name_parts.append(lines[i].strip())
        i += 1
    zone_name = " ".join(name_parts).rstrip("-").strip()
    issued = lines[i].strip() if i < len(lines) else ""
    i += 1

    headlines, periods = [], []
    current_head = None
    current_period = None

    for ln in lines[i:]:
        s = ln.strip()
        if s.startswith("$$"):
            break
        if not s:
            # blank line ends a wrapped headline but not a period
            if current_head is not None:
                headlines.append(_clean_headline(current_head))
                current_head = None
            continue

        pm = _PERIOD_LINE.match(s)
        if pm and not s.startswith("..."):
            if current_period:
                periods.append(current_period)
            current_period = [pm.group(1).strip().title(), pm.group(2).strip()]
            continue

        if s.startswith("...") and current_period is None:
            current_head = s if current_head is None else current_head + " " + s
            if s.endswith("...") and len(s) > 3:
                headlines.append(_clean_headline(current_head))
                current_head = None
            continue

        if current_head is not None:
            current_head += " " + s
            if s.endswith("..."):
                headlines.append(_clean_headline(current_head))
                current_head = None
            continue

        if current_period:
            current_period[1] += " " + s

    if current_period:
        periods.append(current_period)

    return {
        "zone_name": zone_name,
        "issued": issued,
        "expires": expires,
        "headlines": headlines,
        "periods": [(n, re.sub(r"\s+", " ", t).strip()) for n, t in periods],
    }


def _clean_headline(h: str) -> str:
    h = re.sub(r"\s+", " ", h).strip().strip(".").strip()
    h = h.capitalize()
    # restore time-zone / AM-PM abbreviations that capitalize() lowercased
    h = re.sub(r"\b(am|pm|est|edt|nm|kt)\b", lambda m: m.group(1).upper(), h)
    return re.sub(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
                  lambda m: m.group(1).capitalize(), h)


# ---- Format for Discord ----------------------------------------------------


def pick_color(headlines) -> int:
    text = " ".join(headlines).upper()
    if "WARNING" in text:
        return COLOR_WARNING
    if text:
        return COLOR_ADVISORY
    return COLOR_NORMAL


def build_embed(zone: str, label: str, fc: dict, n_periods: int) -> dict:
    lines = []
    for h in fc["headlines"]:
        icon = "🔴" if "WARNING" in h.upper() else "🟠"
        lines.append(f"{icon} **{h}**")
    if fc["headlines"]:
        lines.append("")
    for name, text in fc["periods"][:n_periods]:
        lines.append(f"**{name}:** {text}")

    stale = fc["expires"] and fc["expires"] < datetime.now(timezone.utc)
    if stale:
        lines.append("\n⚠️ _This forecast has expired; a newer one may not be posted yet._")

    return {
        "title": f"{label} ({zone})",
        "url": ZONE_PAGE.format(zone=zone.lower()),
        "description": "\n".join(lines)[:4000],
        "color": pick_color(fc["headlines"]),
        "footer": {"text": f"Issued {fc['issued']}"},
    }


def error_embed(zone: str, label: str, err: Exception) -> dict:
    return {
        "title": f"{label} ({zone})",
        "url": ZONE_PAGE.format(zone=zone.lower()),
        "description": f"Forecast unavailable right now ({type(err).__name__}).",
        "color": COLOR_ERROR,
    }


def build_all_embeds(n_periods: int) -> tuple:
    """Fetch every zone and return (embeds, failures). A failed zone gets a gray error embed."""
    embeds, failures = [], 0
    for zone, label in ZONES:
        try:
            fc = parse_zone_forecast(fetch_zone_text(zone))
            embeds.append(build_embed(zone, label, fc, n_periods))
        except Exception as e:  # one bad zone shouldn't sink the whole post
            failures += 1
            print(f"[{zone}] {type(e).__name__}: {e}", file=sys.stderr)
            embeds.append(error_embed(zone, label, e))

    # Keep the whole message under Discord's 6000-char limit
    total = sum(len(e.get("title", "")) + len(e.get("description", "")) for e in embeds)
    if total > 5500:
        for e in embeds:
            e["description"] = e["description"][: 5500 // len(embeds)]
    return embeds, failures


# ---- Post ------------------------------------------------------------------


def post_to_discord(webhook: str, embeds: list) -> None:
    payload = {
        "username": "NJ Marine Forecast",
        "content": f"🌊 **NY Harbor → Cape May marine forecast** (National Weather Service)\n_{FOOTER}_",
        "embeds": embeds,  # Discord allows up to 10 embeds / 6000 chars per message
        "allowed_mentions": {"parse": []},
    }
    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"Discord returned HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        # Surface Discord's reason (bad webhook, rate limit, invalid embed) without the URL.
        body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Discord returned HTTP {e.code}: {body}") from None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting")
    ap.add_argument("--periods", type=int, default=2, help="forecast periods per zone (default 2)")
    args = ap.parse_args()

    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook and not args.dry_run:
        print("Set DISCORD_WEBHOOK_URL (or use --dry-run).", file=sys.stderr)
        return 2

    embeds, failures = build_all_embeds(args.periods)

    if args.dry_run:
        print(json.dumps(embeds, indent=2, ensure_ascii=False))
    elif failures < len(ZONES):
        post_to_discord(webhook, embeds)
        print(f"Posted {len(embeds) - failures}/{len(ZONES)} zones.")
    else:
        print("All zones failed; nothing posted.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())