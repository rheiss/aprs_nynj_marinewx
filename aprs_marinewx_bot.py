#!/usr/bin/env python3
"""
aprs_marinewx_bot.py - APRS message bot for the NWS marine forecast, NY Harbor to Cape May.
Message the bot's callsign from any APRS radio or app and it replies.

Commands (case doesn't matter):
  SANDY  (or ANZ450, 450)   hazards and worst wind/seas for that zone, this period
  SANDY 3                   also the next periods, up to 3 in all
  HAZ                       active hazards for all five zones
  HELP  (or ?)              the command list
Zones: NYH/NYC (ANZ338), SANDY (ANZ450), MANASQ/LBI (ANZ451), AC (ANZ452), CAPEMAY (ANZ453)

It logs into APRS-IS, receives only messages addressed to it, acks each one, and
answers. Replies are retried until acked (3 tries). To keep airtime and NWS polite,
it answers a station at most 6 times per 5 minutes (going over gets one notice, then
silence) and caches NWS data for 15 minutes.

Every message in and out is kept in SQLite (aprs_marinewx_db.py), by default in
data/marinewx.db next to this script. Set MARINEWX_DB to another path, or to "off".

It also asks APRS-IS for the position reports of stations that have messaged it, and
keeps each one only as its 6-character grid square (about 4 x 5 km), never the exact
spot. With APRSFI_API_KEY set, a station with no position heard yet is looked up once
on aprs.fi.

Usage:
  python3 aprs_marinewx_bot.py --ask "SANDY 2"                  # print a reply; no APRS-IS
  python3 aprs_marinewx_bot.py --ask HAZ --samples samples      # same, from saved files
  APRS_BOT_CALLSIGN=YOURCALL-12 python3 aprs_marinewx_bot.py --server localhost:14580
                                                                 # against fake_aprsis.py
  APRS_BOT_CALLSIGN=YOURCALL-12 APRS_PASSCODE=12345 python3 aprs_marinewx_bot.py
                                                                 # live, rotate.aprs2.net

Standard library only. Runs until Ctrl-C and reconnects by itself if the link drops.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aprs_marinewx_db import MessageStore
from aprs_marinewx_grid import to_grid
from aprs_marinewx_discord import ZONES, fetch_zone_text, parse_zone_forecast
from aprs_marinewx_lora import (APRS_MAX, SHORT, TOCALL, bulletin_text, fetch_alerts,
                                format_hazard, hazards_by_zone, wind_seas)

VERSION = "marinewx-bot 0.2"
DEFAULT_SERVER = "rotate.aprs2.net:14580"
DEFAULT_DB = Path(__file__).resolve().parent / "data" / "marinewx.db"

CACHE_SECONDS = 15 * 60          # reuse NWS data this long
RETRY_GAPS = (45, 90, 120)       # wait after each send of a reply; 3 sends, then give up
DUP_SECONDS = 30 * 60            # a repeated message number within this is a retry: ack only
RATE_WINDOW, RATE_MAX = 300, 6   # answers per station per window
HELP_EVERY = 30 * 60             # "unknown command" reply at most this often per station
MAX_PERIODS = 3
MAX_REPLIES = 4                  # messages per answer
MAX_TRACKED = 50                 # stations whose positions we ask APRS-IS for
POSITION_EVERY = 30 * 60         # store an unchanged grid square at most this often
LOOKUP_EVERY = 6 * 3600          # aprs.fi lookups per station at most this often
APRSFI_URL = "https://api.aprs.fi/api/get?name={call}&what=loc&apikey={key}&format=json"

ALIASES = {
    "ANZ338": ("338", "NYH", "NYC", "HARBOR", "NYHARBOR"),
    "ANZ450": ("450", "SANDY", "SANDYHOOK"),
    "ANZ451": ("451", "MANASQ", "MANASQUAN", "LBI", "BARNEGAT"),
    "ANZ452": ("452", "AC", "ACY", "ATLANTICCITY"),
    "ANZ453": ("453", "CAPEMAY", "CM", "WILDWOOD"),
}
ZONE_FOR = {alias: z for z, names in ALIASES.items() for alias in (z, *names)}

HELP = [
    "Zones: NYH SANDY MANASQ AC CAPEMAY (or ANZ450). Add 2 or 3 for more",
    "HAZ = all hazards. Unofficial NWS relay; check weather.gov/marine",
]
UNKNOWN = "Unknown cmd. Send HELP, or a zone: NYH SANDY MANASQ AC CAPEMAY"
UNAVAILABLE = "NWS forecast unavailable right now. See weather.gov/marine"

PERIODS = {"TODAY": "Tdy", "REST OF TODAY": "Tdy", "THIS AFTERNOON": "Aftn",
           "TONIGHT": "Tngt", "REST OF TONIGHT": "Tngt", "THIS EVENING": "Eve",
           "OVERNIGHT": "Ovnt"}


# ---- APRS packets -----------------------------------------------------------

_MSG = re.compile(r"^:([^:]{9}):(.*)$")


def parse_message(line: str):
    """'SRC>DEST,PATH::ADDRESSEE:text{12' -> (src, addressee, text, msgno or None).
    None for anything that isn't an APRS message (positions, comments, ...)."""
    if line.startswith("#") or ":" not in line:
        return None
    header, _, payload = line.partition(":")
    if ">" not in header:
        return None
    if payload.startswith("}"):                 # third-party packet: look inside
        return parse_message(payload[1:])
    m = _MSG.match(payload)
    if not m:
        return None
    src = header.split(">", 1)[0].strip().upper()
    body, msgno = m.group(2), None
    if "{" in body:
        body, _, msgno = body.rpartition("{")
        msgno = msgno.split("}", 1)[0][:5] or None   # reply-ack form "{MM}AA" -> "MM"
    return src, m.group(1).strip().upper(), body.strip(), msgno


_PLAIN = re.compile(r"^(\d{2})([0-9 ]{2}\.[0-9 ]{2})([NS]).(\d{3})([0-9 ]{2}\.[0-9 ]{2})([EW])")


def parse_position(line: str):
    """'SRC>DEST,PATH:!4044.16N/07410.32W-...' -> (src, lat, lon), or None for anything
    that isn't a position report. Reads plain, compressed and Mic-E positions."""
    if line.startswith("#") or ":" not in line:
        return None
    header, _, payload = line.partition(":")
    if ">" not in header or not payload:
        return None
    if payload.startswith("}"):                 # third-party packet: look inside
        return parse_position(payload[1:])
    src, _, rest = header.partition(">")
    dest = rest.split(",", 1)[0]
    kind, body = payload[0], payload[1:]
    try:
        if kind in "!=":
            pos = _plain_or_compressed(body)
        elif kind in "/@":                      # after a 7-character timestamp
            pos = _plain_or_compressed(body[7:])
        elif kind in "`'":
            pos = _mic_e(dest, body)
        else:
            return None
    except (ValueError, IndexError):
        return None
    if pos is None:
        return None
    lat, lon = pos
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return src.strip().upper(), lat, lon


def _plain_or_compressed(body: str):
    if m := _PLAIN.match(body):
        lat = int(m[1]) + float(m[2].replace(" ", "0")) / 60
        lon = int(m[4]) + float(m[5].replace(" ", "0")) / 60
        return (-lat if m[3] == "S" else lat), (-lon if m[6] == "W" else lon)
    table = body[:1]
    if len(body) >= 9 and (table in "/\\" or "A" <= table <= "Z" or "a" <= table <= "j"):
        return 90 - _base91(body[1:5]) / 380926, -180 + _base91(body[5:9]) / 190463
    return None


def _base91(chars: str) -> int:
    n = 0
    for c in chars:
        if not 33 <= ord(c) <= 123:
            raise ValueError("not base 91")
        n = n * 91 + ord(c) - 33
    return n


def _mic_e(dest: str, body: str):
    """Mic-E (Kenwood, Yaesu, many trackers): latitude in the destination call,
    longitude in the first three bytes of the body."""
    d = dest.split("-")[0]
    if len(d) < 6 or len(body) < 3:
        return None
    digits = ""
    for c in d[:6]:
        if c.isdigit():
            digits += c
        elif "A" <= c <= "J":
            digits += str(ord(c) - 65)
        elif "P" <= c <= "Y":
            digits += str(ord(c) - 80)
        elif c in "KLZ":                          # position ambiguity
            digits += "0"
        else:
            return None
    lat = int(digits[:2]) + (int(digits[2:4]) + int(digits[4:6]) / 100) / 60
    north, offset, west = ("P" <= d[3] <= "Z"), ("P" <= d[4] <= "Z"), ("P" <= d[5] <= "Z")
    deg = ord(body[0]) - 28 + (100 if offset else 0)
    if 180 <= deg <= 189:
        deg -= 80
    elif 190 <= deg <= 199:
        deg -= 190
    mins, hundredths = ord(body[1]) - 28, ord(body[2]) - 28
    if mins >= 60:
        mins -= 60
    if not (0 <= deg <= 179 and 0 <= mins <= 59 and 0 <= hundredths <= 99):
        return None
    lon = deg + (mins + hundredths / 100) / 60
    return (lat if north else -lat), (-lon if west else lon)


def aprsfi_lookup(key: str, timeout: int = 10):
    """A lookup_position for Bot: a station's last position on aprs.fi, if heard in
    the last 30 days. The key is never logged."""
    def lookup(call: str):
        url = APRSFI_URL.format(call=urllib.parse.quote(call), key=urllib.parse.quote(key))
        req = urllib.request.Request(url, headers={"User-Agent": f"{VERSION} (aprs_nynj_marinewx)"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        for entry in data.get("entries") or []:
            heard = datetime.fromtimestamp(int(entry.get("lasttime", 0)), timezone.utc)
            if datetime.now(timezone.utc) - heard <= timedelta(days=30):
                return float(entry["lat"]), float(entry["lng"])
        return None
    return lookup


def clean(text: str) -> str:
    """APRS message text: ASCII, at most 67 characters, none of | ~ { (reserved)."""
    text = text.encode("ascii", "ignore").decode()
    return re.sub(r"[|~{]", "-", text)[:APRS_MAX]


def pack(items: list[str], sep: str = "; ") -> list[str]:
    """Join short items into as few messages as fit in 67 characters each."""
    msgs, cur = [], ""
    for item in items:
        item = item[:APRS_MAX]
        joined = f"{cur}{sep}{item}" if cur else item
        if len(joined) <= APRS_MAX:
            cur = joined
        else:
            msgs.append(cur)
            cur = item
    return msgs + [cur] if cur else msgs


def short_period(name: str) -> str:
    """'Today' -> 'Tdy', 'Sun Night' -> 'SunNt', 'Mon' -> 'Mon'."""
    n = name.upper()
    if n in PERIODS:
        return PERIODS[n]
    words = n.split()
    return words[0][:3].title() + ("Nt" if "NIGHT" in words[1:] else "")


def zone_list(zones: list[str]) -> str:
    """['ANZ450', 'ANZ451', 'ANZ452'] -> 'ANZ450-452'."""
    runs: list[list[int]] = []
    for n in sorted(int(z[3:]) for z in zones):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return "ANZ" + ",".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


# ---- The bot ----------------------------------------------------------------


class NoHistory:
    """Stands in for MessageStore when history is off: every call does nothing."""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None



class Bot:
    """Message handling with no networking, so it can be tested on its own.
    handle_line() takes one line from APRS-IS and returns the lines to send back;
    due_retries() returns replies to resend because no ack came."""

    def __init__(self, callsign: str, fetch_forecast=fetch_zone_text, fetch_hazards=None,
                 clock=time.monotonic, now=lambda: datetime.now(timezone.utc),
                 history=None, lookup_position=None):
        self.call = callsign.upper()
        self.history = history or NoHistory()
        self.lookup_position = lookup_position      # call -> (lat, lon) or None, e.g. aprs.fi
        self.fetch_forecast = fetch_forecast
        self.fetch_hazards = fetch_hazards or (lambda: fetch_alerts([z for z, _ in ZONES]))
        self.clock, self.now = clock, now
        self.cache: dict = {}
        self.seen: dict = {}        # (src, msgno or text) -> when
        self.asked: dict = {}       # src -> [when, ...]
        self.helped: dict = {}      # src -> when we last sent UNKNOWN
        self.limited: dict = {}     # src -> when we last sent the rate-limit notice
        self.pending: dict = {}     # our msgno -> {to, text, sends, due}
        # Start from the wall clock, not 1: a phone that already holds our "{1" from
        # before a restart treats a new "{1" as a duplicate, acks it and never shows
        # it. Seconds climb faster than we send, so a restart lands past old numbers.
        self.next_id = int(time.time()) % 99999 + 1
        # Stations that use the bot, most recent first: we ask APRS-IS for their
        # positions. Restored from the history so a restart keeps following them.
        self.users: dict = {c: -1.0 - i for i, c in
                            enumerate(self.history.recent_stations() or [])}
        self.filter_changed = False
        self.located: dict = {}     # station -> (grid, when stored)
        self.looked_up: dict = {}   # station -> when we last asked aprs.fi
        self.to_look_up: list = []

    # -- incoming --

    def handle_line(self, line: str) -> list[str]:
        if pos := parse_position(line):
            self.note_position(*pos, source="APRS-IS")
            return []
        p = parse_message(line)
        if p is None:
            return []
        src, addressee, text, msgno = p
        if addressee != self.call or src == self.call:
            return []
        if m := re.fullmatch(r"(ack|rej)(\w{1,5})(?:\}\w*)?", text):   # about one of our replies
            self.history.received(src, text, None, m.group(1))
            if self.pending.pop(m.group(2), None):
                self.history.finished(src, m.group(2),
                                      "acked" if m.group(1) == "ack" else "rejected")
            return []

        now = self.clock()
        self._forget(now)
        self.note_user(src, now)
        out = []
        if msgno:
            key = (src, msgno)
        else:
            key = (src, "text:" + text.upper())
        repeat = key in self.seen
        row = self.history.received(src, text, msgno, "duplicate" if repeat else "request")
        if msgno:
            out.append(self.packet(src, f"ack{msgno}"))     # always ack, even a retry
            self.history.sent_ack(src, msgno)
        if repeat:
            return out                                       # already answered
        self.seen[key] = now

        result, replies = self.answer(src, text, now)
        self.history.result(row, result)
        for reply in replies[:MAX_REPLIES]:
            out.append(self.send(src, reply, row))
        return out

    # -- where users are --

    def note_user(self, src: str, now: float) -> None:
        if src not in self.users:
            self.filter_changed = True
        self.users[src] = now
        if (self.lookup_position and src not in self.located and src not in self.to_look_up
                and now - self.looked_up.get(src, -LOOKUP_EVERY) >= LOOKUP_EVERY):
            self.to_look_up.append(src)

    def note_position(self, station: str, lat: float, lon: float, source: str) -> None:
        """Keep a user's position as its grid square only, never the exact spot."""
        if station not in self.users:
            return                                   # not someone who used the bot
        grid, now = to_grid(lat, lon), self.clock()
        last = self.located.get(station)
        if last and last[0] == grid and now - last[1] < POSITION_EVERY:
            return
        self.located[station] = (grid, now)
        self.history.position(station, grid, source)
        log(f"Position {station} {grid} ({source})")

    def aprs_filter(self) -> str:
        """APRS-IS filter: messages to us, plus everything from recent users (b/)."""
        calls = sorted(self.users, key=self.users.get, reverse=True)[:MAX_TRACKED]
        return f"g/{self.call}" + (f" b/{'/'.join(calls)}" if calls else "")

    def do_lookups(self) -> None:
        """Ask aprs.fi for users with no position heard yet. Called after replies
        are sent, so a slow lookup never delays an answer."""
        while self.to_look_up:
            call = self.to_look_up.pop(0)
            self.looked_up[call] = self.clock()
            if call in self.located:
                continue
            try:
                pos = self.lookup_position(call)
            except Exception as e:
                log(f"aprs.fi lookup for {call} failed: {type(e).__name__}")
                continue
            if pos:
                self.note_position(call, *pos, source="aprs.fi")

    def answer(self, src: str, text: str, now: float) -> tuple[str, list[str]]:
        """(what was asked, for the history: a zone, help, haz, unknown, limited
        or ignored) and the reply texts."""
        recent = [t for t in self.asked.get(src, []) if now - t < RATE_WINDOW]
        if len(recent) >= RATE_MAX:
            self.asked[src] = recent
            # Say why once, then stay quiet until the window clears (no loops with bots).
            if now - self.limited.get(src, -RATE_WINDOW) < RATE_WINDOW:
                return "limited", []
            self.limited[src] = now
            wait = int((recent[0] + RATE_WINDOW - now) // 60) + 1
            return "limited", [f"Limit {RATE_MAX} requests per {RATE_WINDOW // 60} min. "
                               f"Try again in {wait} min"]
        self.asked[src] = recent + [now]

        words = text.upper().split()
        if not words:
            return "ignored", []
        if words[0] in ("?", "HELP", "H", "INFO"):
            return "help", HELP
        if words[0] in ("HAZ", "HAZARDS", "ALERTS"):
            return "haz", self.hazards_all()
        if words[0] in ZONE_FOR:
            n = int(words[1]) if len(words) > 1 and words[1].isdigit() else 1
            zone = ZONE_FOR[words[0]]
            return zone, self.zone_reply(zone, max(1, min(MAX_PERIODS, n)))
        # Unknown command: point to HELP, but rarely, so two bots can't talk forever.
        if now - self.helped.get(src, -HELP_EVERY) < HELP_EVERY:
            return "unknown", []
        self.helped[src] = now
        return "unknown", [UNKNOWN]

    # -- answers --

    def zone_reply(self, zone: str, n_periods: int) -> list[str]:
        try:
            fc = self.forecast(zone)
        except Exception as e:
            log(f"[{zone}] forecast failed: {type(e).__name__}: {e}")
            return [UNAVAILABLE]
        hz = self.hazards()
        first = bulletin_text(zone, fc, None if hz is None else hz.get(zone, []), self.now())
        more = [f"{short_period(name)} {' '.join(wind_seas(text))}"
                for name, text in fc["periods"][1:n_periods]]
        return [first] + pack(more)

    def hazards_all(self) -> list[str]:
        hz = self.hazards()
        if hz is None:
            return ["NWS alerts unavailable right now. See weather.gov/marine"]
        groups: dict[str, list[str]] = {}            # same hazards -> one line for many zones
        for zone, _ in ZONES:
            if hz.get(zone):
                text = ";".join(format_hazard(h, self.now()) for h in hz[zone])
                groups.setdefault(text, []).append(zone)
        if not groups:
            return ["No marine hazards in effect, NY Harbor to Cape May"]
        return pack([f"{zone_list(zones)} {text}" for text, zones in groups.items()])

    def forecast(self, zone: str) -> dict:
        return self._cached(zone, lambda: parse_zone_forecast(self.fetch_forecast(zone)))

    def hazards(self) -> dict | None:
        try:
            alerts = self._cached("alerts", self.fetch_hazards)
        except Exception as e:
            log(f"NWS alerts failed: {type(e).__name__}: {e}")
            return None
        return hazards_by_zone(alerts, self.now())

    def _cached(self, key, fetch):
        hit = self.cache.get(key)
        if hit and self.clock() - hit[0] < CACHE_SECONDS:
            return hit[1]
        try:
            value = fetch()                           # a failure isn't cached
        except Exception as e:
            self.history.event("nws_failed", f"{key}: {type(e).__name__}: {e}")
            raise
        self.history.event("nws", key)
        self.cache[key] = (self.clock(), value)
        return value

    # -- outgoing --

    def packet(self, to: str, text: str) -> str:
        return f"{self.call}>{TOCALL},TCPIP*::{to.ljust(9)}:{text}"

    def send(self, to: str, text: str, reply_to: int | None = None) -> str:
        """A reply with a message number, remembered until it's acked."""
        text, msgno = clean(text), str(self.next_id)
        self.next_id = self.next_id % 99999 + 1
        self.pending[msgno] = {"to": to, "text": text, "sends": 1,
                               "due": self.clock() + RETRY_GAPS[0]}
        self.history.sent_reply(to, text, msgno, reply_to)
        return self.packet(to, f"{text}{{{msgno}")

    def due_retries(self) -> list[str]:
        now, out = self.clock(), []
        for msgno, p in list(self.pending.items()):
            if now < p["due"]:
                continue
            if p["sends"] >= len(RETRY_GAPS):
                del self.pending[msgno]                 # never acked: give up
                self.history.finished(p["to"], msgno, "expired")
                continue
            p["sends"] += 1
            self.history.resent(p["to"], msgno)
            p["due"] = now + RETRY_GAPS[p["sends"] - 1]
            out.append(self.packet(p["to"], f"{p['text']}{{{msgno}"))
        return out

    def _forget(self, now: float) -> None:
        for k in [k for k, t in self.seen.items() if now - t > DUP_SECONDS]:
            del self.seen[k]


# ---- APRS-IS connection ------------------------------------------------------


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def run(bot: Bot, server: str, passcode: str) -> None:
    host, _, port = server.rpartition(":")
    backoff = 5
    while True:
        try:
            with socket.create_connection((host, int(port)), timeout=30) as s:
                s.settimeout(1.0)
                log(f"Connected to {server}")
                bot.history.event("connected", server)
                s.sendall(f"user {bot.call} pass {passcode} vers {VERSION} "
                          f"filter {bot.aprs_filter()}\r\n".encode())
                bot.filter_changed = False
                buf, last_rx = b"", time.monotonic()
                while True:
                    try:
                        chunk = s.recv(4096)
                        if not chunk:
                            raise ConnectionError("server closed the connection")
                        buf, last_rx = buf + chunk, time.monotonic()
                    except socket.timeout:
                        pass
                    while b"\n" in buf:
                        raw, buf = buf.split(b"\n", 1)
                        line = raw.decode("utf-8", "replace").strip()
                        if line.startswith("# logresp"):
                            log(line[2:])
                            if "unverified" in line:
                                log("Login not verified: check APRS_PASSCODE. "
                                    "An unverified bot can't send, so stopping.")
                                return
                            bot.history.event("login", server_name(line))
                            backoff = 5
                        elif line and not line.startswith("#"):
                            if parse_message(line):   # positions: never log the exact spot
                                log(f"RX {line}")
                            try:
                                out = bot.handle_line(line)
                            except Exception as e:     # a bug must not kill the bot
                                log(f"Error handling line: {type(e).__name__}: {e}")
                                out = []
                            transmit(s, out)
                    transmit(s, bot.due_retries())
                    if bot.filter_changed:
                        bot.filter_changed = False
                        log(f"Filter now {bot.aprs_filter()}")
                        s.sendall(f"#filter {bot.aprs_filter()}\r\n".encode())
                    if bot.to_look_up:
                        bot.do_lookups()
                    if time.monotonic() - last_rx > 120:
                        raise ConnectionError("nothing from the server for 2 minutes")
        except (OSError, ConnectionError) as e:
            log(f"Disconnected ({e}); reconnecting in {backoff}s")
            bot.history.event("disconnected", str(e))
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)


def server_name(logresp: str) -> str:
    """'# logresp N0CALL-12 verified, server T2FINLAND' -> 'T2FINLAND'."""
    m = re.search(r"server (\S+)", logresp)
    return m.group(1) if m else logresp.lstrip("# ")


def transmit(s: socket.socket, lines: list[str]) -> None:
    for line in lines:
        log(f"TX {line}")
        s.sendall((line + "\r\n").encode("ascii", "replace"))


def main() -> int:
    ap = argparse.ArgumentParser(description="APRS bot that answers with NWS marine forecasts.")
    ap.add_argument("--server", default=os.environ.get("APRSIS_SERVER", DEFAULT_SERVER),
                    help=f"APRS-IS HOST:PORT (default {DEFAULT_SERVER})")
    ap.add_argument("--ask", metavar="TEXT",
                    help="print the reply to one message and exit; doesn't connect to APRS-IS")
    ap.add_argument("--samples", metavar="DIR",
                    help="with --ask: use saved NWS files (and DIR/alerts.json) instead of fetching")
    args = ap.parse_args()

    callsign = os.environ.get("APRS_BOT_CALLSIGN", "N0CALL-12").upper()

    if args.ask:
        kw = {}
        if args.samples:
            alerts = json.loads((Path(args.samples) / "alerts.json").read_text())
            kw = {"fetch_forecast": lambda z: (Path(args.samples) / f"{z.lower()}.txt").read_text(),
                  "fetch_hazards": lambda: alerts,
                  "now": lambda: datetime.fromisoformat(alerts["updated"])}
        bot = Bot(callsign, **kw)
        for line in bot.handle_line(f"N0TEST>APRS,TCPIP*::{callsign.ljust(9)}:{args.ask}{{1"):
            print(line)
        return 0

    local = args.server.split(":")[0] in ("localhost", "127.0.0.1", "::1")
    passcode = os.environ.get("APRS_PASSCODE", "-1")
    if not local:
        if callsign.startswith("N0CALL"):
            print("Set APRS_BOT_CALLSIGN to your callsign with a spare SSID, e.g. YOURCALL-12.",
                  file=sys.stderr)
            return 2
        if passcode == "-1":
            print("Set APRS_PASSCODE: the bot must log in verified to send replies.",
                  file=sys.stderr)
            return 2
    log(f"{VERSION} as {callsign}, server {args.server}. Ctrl-C to stop.")
    history = open_history(os.environ.get("MARINEWX_DB", str(DEFAULT_DB)))
    key = os.environ.get("APRSFI_API_KEY", "").strip()
    bot = Bot(callsign, history=history, lookup_position=aprsfi_lookup(key) if key else None)
    bot.history.event("start", f"{VERSION} as {callsign}")
    try:
        run(bot, args.server, passcode)
    except KeyboardInterrupt:
        log("Stopped.")
        bot.history.event("stopped")
    return 0


def open_history(path: str):
    """The message store at path, or None if it's "off" or can't be opened.
    History is a nice-to-have: without it the bot still answers."""
    if path.lower() in ("", "off", "none"):
        log("Message history off")
        return None
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        store = MessageStore(path, warn=log)
    except Exception as e:
        log(f"Message history off: can't open {path} ({type(e).__name__}: {e})")
        return None
    log(f"Message history in {path}")
    return store


if __name__ == "__main__":
    sys.exit(main())
