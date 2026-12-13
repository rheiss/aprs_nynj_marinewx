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
from datetime import datetime, timezone
from pathlib import Path

from aprs_marinewx_db import MessageStore
from aprs_marinewx_discord import ZONES, fetch_zone_text, parse_zone_forecast
from aprs_marinewx_lora import (APRS_MAX, SHORT, TOCALL, bulletin_text, fetch_alerts,
                                format_hazard, hazards_by_zone, wind_seas)

VERSION = "marinewx-bot 0.1"
DEFAULT_SERVER = "rotate.aprs2.net:14580"
DEFAULT_DB = Path(__file__).resolve().parent / "data" / "marinewx.db"

CACHE_SECONDS = 15 * 60          # reuse NWS data this long
RETRY_GAPS = (45, 90, 120)       # wait after each send of a reply; 3 sends, then give up
DUP_SECONDS = 30 * 60            # a repeated message number within this is a retry: ack only
RATE_WINDOW, RATE_MAX = 300, 6   # answers per station per window
HELP_EVERY = 30 * 60             # "unknown command" reply at most this often per station
MAX_PERIODS = 3
MAX_REPLIES = 4                  # messages per answer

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
                 history=None):
        self.call = callsign.upper()
        self.history = history or NoHistory()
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

    # -- incoming --

    def handle_line(self, line: str) -> list[str]:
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
                          f"filter g/{bot.call}\r\n".encode())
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
                            log(f"RX {line}")
                            try:
                                out = bot.handle_line(line)
                            except Exception as e:     # a bug must not kill the bot
                                log(f"Error handling line: {type(e).__name__}: {e}")
                                out = []
                            transmit(s, out)
                    transmit(s, bot.due_retries())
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
    bot = Bot(callsign, history=history)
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
