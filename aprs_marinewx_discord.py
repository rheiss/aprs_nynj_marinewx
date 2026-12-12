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
  # or several channels: DISCORD_WEBHOOK_URLS="https://...one https://...two"
  export NWS_USER_AGENT="nj-lora-aprs-marine-wx (YOURCALL, you@example.com)"
  python3 aprs_marinewx_discord.py              # fetch + post
  python3 aprs_marinewx_discord.py --dry-run    # fetch + print, don't post
  python3 aprs_marinewx_discord.py --periods 3  # include 3 forecast periods

Cron example (6:15 AM daily, after the ~4 AM CWF issuance):
  15 6 * * * DISCORD_WEBHOOK_URL=... /usr/bin/python3 /home/pi/aprs_marinewx_discord.py

No third-party packages required (Python 3.8+).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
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

# Land zones along the ocean beaches, Sandy Hook to Cape May (all NWS Mount Holly).
# Only their beach and coastal alerts are shown (BEACH_EVENTS), not inland weather.
BEACH_ZONES = [
    ("NJZ014", "Eastern Monmouth"),
    ("NJZ026", "Coastal Ocean"),
    ("NJZ025", "Coastal Atlantic"),
    ("NJZ024", "Atlantic Coastal Cape May"),
]
BEACH_EVENTS = {
    "Rip Current Statement", "Beach Hazards Statement",
    "High Surf Advisory", "High Surf Warning",
    "Coastal Flood Statement", "Coastal Flood Advisory",
    "Coastal Flood Watch", "Coastal Flood Warning",
    "Storm Surge Watch", "Storm Surge Warning",
    "Tropical Storm Watch", "Tropical Storm Warning",
    "Hurricane Watch", "Hurricane Warning", "Extreme Wind Warning",
    "Tsunami Advisory", "Tsunami Watch", "Tsunami Warning",
}
BEACH_PAGE = "https://www.weather.gov/phi/"
ALERTS_URL = "https://api.weather.gov/alerts/active?zone={zones}"

# NWS asks for an identifying User-Agent: set NWS_USER_AGENT to your call / contact.
USER_AGENT = os.environ.get("NWS_USER_AGENT", "nj-lora-aprs-marine-wx (N0CALL, you@example.com)")

FOOTER = "Unofficial relay of NWS forecasts. Check weather.gov/marine before heading out."

# Embed colors
COLOR_WARNING = 0xE53935   # gale / storm / hurricane force / special marine warning
COLOR_ADVISORY = 0xFB8C00  # small craft advisory, dense fog, watches
COLOR_NORMAL = 0x1E88E5    # nothing in effect
COLOR_ERROR = 0x757575     # fetch/parse problem

# ---- Logging ---------------------------------------------------------------
# Standard library logging. Every line has a time, a level and the logger name; the
# facts about a run are key=value fields (or JSON keys with LOG_FORMAT=json), e.g.
#   2026-12-13 06:15:02 INFO  marinewx.discord built zones_ok=5 zones_failed=0 alerts=ok ...
# Settings come from the environment: LOG_LEVEL (DEBUG, INFO, WARNING, ERROR; default
# INFO) and LOG_FORMAT (text or json; default text). Logs go to stderr; the dry-run JSON
# goes to stdout, so the two never mix.

log = logging.getLogger("marinewx.discord")

# Webhook URLs are secrets. post_to_all never logs them; this filter is a second guard
# that blanks any that slip into a log line anyway (in a message or an exception).
_WEBHOOK_URL = re.compile(r"https?://\S*/api/webhooks/\S+")


class RedactWebhooks(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _WEBHOOK_URL.sub("<webhook>", record.getMessage())
        record.args = None
        if record.exc_info and record.exc_info[1] is not None:
            record.exc_text = _WEBHOOK_URL.sub(
                "<webhook>", logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def _fields(record: logging.LogRecord) -> dict:
    return getattr(record, "fields", None) or {}


class TextFormatter(logging.Formatter):
    """'2026-12-13 06:15:02 INFO  marinewx.discord message key=value ...'"""

    def __init__(self):
        super().__init__("%(asctime)s %(levelname)-5s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        extra = " ".join(f"{k}={_quote(v)}" for k, v in _fields(record).items())
        if extra:
            first, sep, rest = text.partition("\n")     # keep fields on the first line
            text = f"{first} {extra}{sep}{rest}"
        return text


def _quote(v) -> str:
    """Bare when safe, else a JSON string, so quotes inside a value can't break the line."""
    v = str(v)
    return json.dumps(v) if (v == "" or any(c in v for c in ' "=\\')) else v


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for log tools: time, level, logger, msg, plus the fields."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
               "level": record.levelname, "logger": record.name, "msg": record.getMessage(),
               **_fields(record)}
        if record.exc_text or record.exc_info:
            out["error"] = record.exc_text or self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def setup_logging(level: str | None = None, fmt: str | None = None, stream=None) -> None:
    """Configure the marinewx loggers once, from arguments or LOG_LEVEL / LOG_FORMAT."""
    level = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()
    fmt = (fmt or os.environ.get("LOG_FORMAT") or "text").lower()
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    handler.addFilter(RedactWebhooks())
    root = logging.getLogger("marinewx")
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level, logging.INFO))
    root.propagate = False


# ---- Fetch -----------------------------------------------------------------


def fetch_zone_text(zone: str, timeout: int = 20) -> str:
    req = urllib.request.Request(
        ZONE_URL.format(zone=zone.lower()),
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ---- Hazards (NWS alerts API) ----------------------------------------------
# Watches, warnings and advisories come from api.weather.gov, not from the forecast
# headlines: official event names, real start/end times, and ended or cancelled alerts
# drop out. Also used by aprs_marinewx_lora.py and aprs_marinewx_bot.py.


def fetch_alerts(zones: list[str], timeout: int = 20) -> dict:
    req = urllib.request.Request(
        ALERTS_URL.format(zones=",".join(zones)),
        headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _when(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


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


def _clock(dt: datetime, now: datetime) -> str:
    """'11 AM' today, 'Mon 1 PM' another day, '11:30 AM' off the hour. Local time of the alert."""
    hour = dt.hour % 12 or 12
    t = (f"{hour}:{dt.minute:02d}" if dt.minute else f"{hour}") + (" AM" if dt.hour < 12 else " PM")
    if dt.date() == now.astimezone(dt.tzinfo).date():
        return t
    return f"{dt.strftime('%a')} {t}"


def describe_hazard(hz: dict, now: datetime) -> str:
    """'Gale Watch from Mon 1 PM until Tue 3 AM', 'Small Craft Advisory until 11 AM'."""
    text = hz["event"]
    if hz["onset"] and hz["onset"] > now:
        text += f" from {_clock(hz['onset'], now)}"
    if hz["ends"]:
        text += f" until {_clock(hz['ends'], now)}"
    elif not (hz["onset"] and hz["onset"] > now):
        text += " in effect"
    return text


def _icon(event: str) -> str:
    return "🔴" if "warning" in event.lower() else "🟠"


def build_embed(zone: str, label: str, fc: dict, n_periods: int,
                hazards: list | None = None, now: datetime | None = None) -> dict:
    """hazards: this zone's alerts from hazards_by_zone(). None means the alerts lookup
    failed, and the forecast's own headlines are shown instead, marked as such."""
    now = now or datetime.now(timezone.utc)
    lines = []
    if hazards is not None:
        names = [h["event"] for h in hazards]
        lines += [f"{_icon(h['event'])} **{describe_hazard(h, now)}**" for h in hazards]
    else:
        names = fc["headlines"]
        lines += [f"{_icon(h)} **{h}**" for h in fc["headlines"]]
        if fc["headlines"]:
            lines.append("_(NWS alerts unavailable: hazards above are from the forecast text "
                         "and may be out of date.)_")
    if names:
        lines.append("")
    for name, text in fc["periods"][:n_periods]:
        lines.append(f"**{name}:** {text}")

    stale = fc["expires"] and fc["expires"] < now
    if stale:
        lines.append("\n⚠️ _This forecast has expired; a newer one may not be posted yet._")

    return {
        "title": f"{label} ({zone})",
        "url": ZONE_PAGE.format(zone=zone.lower()),
        "description": "\n".join(lines)[:4000],
        "color": pick_color(names),
        "footer": {"text": f"Issued {fc['issued']}"},
    }


def beach_embed(by_zone: dict | None, now: datetime) -> dict:
    """One embed for beach and coastal alerts on the shore, Sandy Hook to Cape May.
    Zones with the same alert are listed together under it."""
    embed = {"title": "Beaches: Sandy Hook → Cape May", "url": BEACH_PAGE}
    if by_zone is None:
        return {**embed, "description": "Beach hazard alerts unavailable right now.",
                "color": COLOR_ERROR}
    groups: dict[str, dict] = {}
    for zone, label in BEACH_ZONES:
        for h in by_zone.get(zone, []):
            if h["event"] in BEACH_EVENTS:
                g = groups.setdefault(describe_hazard(h, now), {"event": h["event"], "areas": []})
                g["areas"].append(label)
    if not groups:
        return {**embed, "description": "No rip current, surf or coastal flood alerts in effect.",
                "color": COLOR_NORMAL}
    lines = [f"{_icon(g['event'])} **{text}**\n{', '.join(g['areas'])}" for text, g in groups.items()]
    return {**embed, "description": "\n".join(lines)[:4000],
            "color": pick_color([g["event"] for g in groups.values()])}


def error_embed(zone: str, label: str, err: Exception) -> dict:
    return {
        "title": f"{label} ({zone})",
        "url": ZONE_PAGE.format(zone=zone.lower()),
        "description": f"Forecast unavailable right now ({type(err).__name__}).",
        "color": COLOR_ERROR,
    }


RETRY_WAIT = 5      # seconds before the one retry of an NWS fetch


def _retry(fetch, what: dict):
    """Call fetch(); if it fails, wait RETRY_WAIT seconds and try once more. NWS's servers
    are sometimes slow for a moment (around issue times especially), and a second try
    usually works. The second failure is raised to the caller."""
    try:
        return fetch()
    except Exception as e:
        log.warning("NWS fetch failed, retrying", extra={"fields": {
            **what, "wait": RETRY_WAIT, "error": f"{type(e).__name__}: {e}"}})
        time.sleep(RETRY_WAIT)
        return fetch()


def build_all_embeds(n_periods: int, fetch=None, get_alerts=None, now: datetime | None = None) -> tuple:
    """Fetch every zone and return (embeds, zone_failures, alerts_ok): one embed per
    marine zone, then one for beach hazards. A zone that fails twice gets a gray error
    embed; if alerts fail twice, the forecast headlines are shown instead. fetch, get_alerts and
    now are for tests and --samples; by default everything comes live from NWS."""
    fetch = fetch or fetch_zone_text
    get_alerts = get_alerts or (lambda: fetch_alerts([z for z, _ in ZONES + BEACH_ZONES]))
    now = now or datetime.now(timezone.utc)
    try:
        by_zone = hazards_by_zone(_retry(get_alerts, {"what": "alerts"}), now)
    except Exception as e:
        log.warning("NWS alerts failed; showing forecast headlines instead",
                    extra={"fields": {"error": f"{type(e).__name__}: {e}"}})
        by_zone = None

    embeds, failures, issued = [], 0, {}
    for zone, label in ZONES:
        try:
            fc = parse_zone_forecast(_retry(lambda: fetch(zone), {"zone": zone}))
            hz = None if by_zone is None else by_zone.get(zone, [])
            embeds.append(build_embed(zone, label, fc, n_periods, hz, now))
            issued[zone] = fc["issued"]
            log.debug("zone parsed", extra={"fields": {
                "zone": zone, "issued": fc["issued"], "periods": len(fc["periods"]),
                "hazards": ",".join(h["event"] for h in hz) if hz else "none"}})
        except Exception as e:  # one bad zone shouldn't sink the whole post
            failures += 1
            log.error("zone failed", extra={"fields": {
                "zone": zone, "error": f"{type(e).__name__}: {e}"}})
            embeds.append(error_embed(zone, label, e))
    embeds.append(beach_embed(by_zone, now))

    beach = (None if by_zone is None else
             sorted({h["event"] for z, _ in BEACH_ZONES for h in by_zone.get(z, [])
                     if h["event"] in BEACH_EVENTS}))
    log.info("built", extra={"fields": {
        "zones_ok": len(ZONES) - failures, "zones_failed": failures,
        "alerts": "ok" if by_zone is not None else "failed",
        "marine_hazards": sum(len(by_zone.get(z, [])) for z, _ in ZONES) if by_zone else 0,
        "beach": "unavailable" if beach is None else (",".join(beach) or "none"),
        "issued": "; ".join(sorted(set(issued.values()))),
    }})

    # Keep the whole message under Discord's 6000-char limit
    total = sum(len(e.get("title", "")) + len(e.get("description", "")) for e in embeds)
    if total > 5500:
        for e in embeds:
            e["description"] = e["description"][: 5500 // len(embeds)]
    return embeds, failures, by_zone is not None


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
        with e:   # close the error response too; Python 3.14 warns if it's left open
            body = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Discord returned HTTP {e.code}: {body}") from None


def webhook_urls(env=None) -> list[str]:
    """Every webhook to post to: DISCORD_WEBHOOK_URLS (separated by spaces, commas or
    new lines) plus DISCORD_WEBHOOK_URL, duplicates removed, in order."""
    env = os.environ if env is None else env
    raw = f"{env.get('DISCORD_WEBHOOK_URLS', '')} {env.get('DISCORD_WEBHOOK_URL', '')}"
    urls = [u for u in re.split(r"[\s,]+", raw) if u]
    return list(dict.fromkeys(urls))


def post_to_all(webhooks: list[str], embeds: list, post=None) -> list[str]:
    """Post the same message to every webhook. One failing doesn't stop the rest.
    Returns a line per failure, naming the webhook by its number (#2), never its URL,
    because the URL is a secret and these lines go to logs."""
    post = post or post_to_discord
    failed = []
    for n, url in enumerate(webhooks, start=1):
        start = time.monotonic()
        try:
            post(url, embeds)
            log.info("posted", extra={"fields": {
                "webhook": n, "seconds": round(time.monotonic() - start, 2)}})
        except Exception as e:
            reason = str(e).replace(url, "<webhook>")
            failed.append(f"webhook #{n} failed: {type(e).__name__}: {reason}")
            log.error("post failed", extra={"fields": {
                "webhook": n, "seconds": round(time.monotonic() - start, 2),
                "error": f"{type(e).__name__}: {reason}"}})
    return failed


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting")
    ap.add_argument("--periods", type=int, default=2, help="forecast periods per zone (default 2)")
    ap.add_argument("--samples", metavar="DIR",
                    help="use saved NWS files (DIR/anz*.txt, DIR/alerts.json) instead of fetching")
    args = ap.parse_args()
    setup_logging()
    started = time.monotonic()

    webhooks = webhook_urls()
    if not webhooks and not args.dry_run:
        log.error("no webhook: set DISCORD_WEBHOOK_URL or DISCORD_WEBHOOK_URLS (or use --dry-run)")
        return 2
    log.info("run started", extra={"fields": {
        "mode": "dry-run" if args.dry_run else "post", "webhooks": len(webhooks),
        "periods": args.periods, "source": args.samples or "nws"}})

    kw = {}
    if args.samples:
        from pathlib import Path
        alerts = json.loads((Path(args.samples) / "alerts.json").read_text())
        kw = {"fetch": lambda z: (Path(args.samples) / f"{z.lower()}.txt").read_text(),
              "get_alerts": lambda: alerts,
              "now": datetime.fromisoformat(alerts["updated"])}
    embeds, failures, alerts_ok = build_all_embeds(args.periods, **kw)

    def done(result: str, code: int, **fields) -> int:
        level = (logging.ERROR if code else
                 logging.WARNING if result == "degraded" else logging.INFO)
        log.log(level, "run finished", extra={"fields": {
            "result": result, **fields, "seconds": round(time.monotonic() - started, 2),
            "exit": code}})
        return code

    if args.dry_run:
        print(json.dumps(embeds, indent=2, ensure_ascii=False))
        return done("dry-run", 0)
    if failures == len(ZONES):
        return done("nothing posted: all zones failed", 1)
    failed = post_to_all(webhooks, embeds)
    ok = len(webhooks) - len(failed)
    if failed:
        result = "partial" if ok else "all webhooks failed"
    else:   # posted everywhere; "degraded" if part of the message is missing
        result = "ok" if (failures == 0 and alerts_ok) else "degraded"
    return done(result, 1 if failed else 0, webhooks_ok=ok, webhooks_failed=len(failed),
                zones_failed=failures, alerts="ok" if alerts_ok else "failed")


if __name__ == "__main__":
    sys.exit(main())