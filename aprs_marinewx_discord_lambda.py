"""
Lambda: fetch NWS marine forecasts (NY Harbor -> Cape May) and RETURN them.
Nothing is posted anywhere - this is the "dry run" version.

Handler:  aprs_marinewx_discord_lambda.lambda_handler
Runtime:  Python 3.12   Timeout: 30 s   Memory: 128 MB   No VPC, no layers.
Env (optional): NWS_USER_AGENT="nj-lora-aprs-marine-wx (YOURCALL, you@example.com)"
Test event (optional): {"periods": 3}
"""

import os
import re
import urllib.request
from datetime import datetime, timezone

ZONES = [
    ("ANZ338", "New York Harbor"),
    ("ANZ450", "Sandy Hook → Manasquan Inlet"),
    ("ANZ451", "Manasquan Inlet → Little Egg Inlet"),
    ("ANZ452", "Little Egg Inlet → Great Egg Inlet"),
    ("ANZ453", "Great Egg Inlet → Cape May"),
]
URL = "https://tgftp.nws.noaa.gov/data/forecasts/marine/coastal/an/{}.txt"
USER_AGENT = os.environ.get("NWS_USER_AGENT", "nj-lora-aprs-marine-wx (N0CALL, you@example.com)")

_ISSUE = re.compile(r"^\d{3,4} (AM|PM) [A-Z]{3,4} \w{3} \w{3} \d{1,2} \d{4}$")
_PERIOD = re.compile(r"^\.([A-Z][A-Z .']*?)\.\.\.(.*)$")
_EXPIRES = re.compile(r"Expires:(\d{12})")


def fetch(zone):
    req = urllib.request.Request(URL.format(zone.lower()), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode("utf-8", errors="replace")


def tidy_headline(h):
    h = re.sub(r"\s+", " ", h).strip(" .").capitalize()
    h = re.sub(r"\b(am|pm|est|edt|nm|kt)\b", lambda m: m.group(1).upper(), h)
    return re.sub(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
                  lambda m: m.group(1).capitalize(), h)


def parse(raw):
    lines = [l.strip() for l in raw.replace("\r", "").split("\n")]
    m = _EXPIRES.search(raw)
    expires = datetime.strptime(m.group(1), "%Y%m%d%H%M").replace(tzinfo=timezone.utc) if m else None

    i = next(n for n, l in enumerate(lines) if l.startswith("ANZ")) + 1
    name = []
    while i < len(lines) and not _ISSUE.match(lines[i]):
        if lines[i]:
            name.append(lines[i])
        i += 1
    issued = lines[i] if i < len(lines) else ""

    headlines, periods, head, period = [], [], None, None
    for s in lines[i + 1:]:
        if s.startswith("$$"):
            break
        if not s:
            if head:
                headlines.append(tidy_headline(head)); head = None
            continue
        pm = _PERIOD.match(s)
        if pm and not s.startswith("..."):
            if period:
                periods.append(period)
            period = {"period": pm.group(1).title(), "text": pm.group(2)}
        elif s.startswith("...") and period is None or head:
            head = s if head is None else f"{head} {s}"
            if s.endswith("...") and len(head) > 3 and head != "...":
                headlines.append(tidy_headline(head)); head = None
        elif period:
            period["text"] += " " + s
    if period:
        periods.append(period)

    return {
        "zone_name": " ".join(name).rstrip("-").strip(),
        "issued": issued,
        "expired": bool(expires and expires < datetime.now(timezone.utc)),
        "headlines": headlines,
        "periods": [{**p, "text": re.sub(r"\s+", " ", p["text"]).strip()} for p in periods],
    }


def lambda_handler(event, context):
    n = int((event or {}).get("periods", 2))
    results, failures = [], 0
    for zone, label in ZONES:
        try:
            fc = parse(fetch(zone))
            fc["periods"] = fc["periods"][:n]
            results.append({"zone": zone, "label": label, **fc})
        except Exception as e:
            failures += 1
            print(f"[{zone}] {type(e).__name__}: {e}")   # -> CloudWatch Logs
            results.append({"zone": zone, "label": label, "error": f"{type(e).__name__}: {e}"})

    if failures == len(ZONES):
        raise RuntimeError("All zones failed")
    return {"ok": len(ZONES) - failures, "failed": failures, "forecasts": results}


if __name__ == "__main__":   # local test: python3 aprs_marinewx_discord_lambda.py
    import json
    print(json.dumps(lambda_handler({}, None), indent=2, ensure_ascii=False))