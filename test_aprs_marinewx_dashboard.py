"""
Tests for the bot dashboard: the numbers it shows, and the page it serves.
Standard library only, no network:

    python3 -m unittest -v
"""

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from aprs_marinewx_bot import RETRY_GAPS, Bot
from aprs_marinewx_dashboard import (Hazards, describe_hazards, load, load_shapes,
                                     make_handler, render, render_map, station_matches)
from aprs_marinewx_db import MessageStore
from aprs_marinewx_discord import hazards_by_zone

SAMPLES = Path(__file__).parent / "samples"
ALERTS = json.loads((SAMPLES / "alerts.json").read_text())
TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 13, 2, 55, tzinfo=timezone.utc)       # 21:55 Dec 12 in New York
BOT = "N0BOT-12"


class Scene:
    """A bot writing to an in-memory history, with a clock we move by hand."""

    def __init__(self):
        self.t = NOW - timedelta(hours=1)
        self.store = MessageStore(":memory:", now=lambda: self.t.isoformat(timespec="seconds"))
        self.mono = 1000.0
        self.bot = Bot(BOT, clock=lambda: self.mono,
                       fetch_forecast=lambda z: (SAMPLES / f"{z.lower()}.txt").read_text(),
                       fetch_hazards=lambda: ALERTS,
                       now=lambda: datetime.fromisoformat(ALERTS["updated"]),
                       history=self.store)
        self.store.db.row_factory = sqlite3.Row

    def wait(self, seconds):
        self.t += timedelta(seconds=seconds)
        self.mono += seconds

    def ask(self, text, src="N0TEST-7", msgno="1", ack=True):
        out = self.bot.handle_line(f"{src}>APRS,TCPIP*::{BOT.ljust(9)}:{text}{{{msgno}")
        if ack:
            self.wait(1)
            for line in out[1:]:
                self.bot.handle_line(f"{src}>APRS,TCPIP*::{BOT.ljust(9)}:ack{line.rsplit('{', 1)[1]}")
        return out

    def give_up(self):
        for _ in range(5):
            self.wait(max(RETRY_GAPS))
            self.bot.due_retries()

    def load(self, **kw):
        return load(self.store.db, now=NOW, tz=TZ, **kw)


class Numbers(unittest.TestCase):
    def setUp(self):
        self.s = Scene()

    def test_counts_delivery_and_ack_time(self):
        self.s.ask("SANDY", msgno="1")
        self.s.ask("nyc", src="W1ABC-9", msgno="2")
        self.s.ask("HAZ", src="W1ABC-9", msgno="3", ack=False)
        self.s.give_up()
        k = self.s.load()["kpi"]
        self.assertEqual((k["requests"], k["stations"]), (3, 2))
        self.assertEqual((k["acked"], k["finished"], k["expired"]), (2, 3, 1))
        self.assertEqual(k["median_ack"], 1)
        self.assertEqual(k["resent"], 1)

    def test_what_was_asked_and_by_hour(self):
        for i, cmd in enumerate(["SANDY", "sandy", "LBI", "help", "what?"]):
            self.s.ask(cmd, msgno=str(i))
            self.s.wait(20)
        d = self.s.load()
        asked = {r["sub"].split(" · ")[0]: r["n"] for r in d["asked"]}
        self.assertEqual((asked["ANZ450"], asked["ANZ451"], asked["ANZ338"]), (2, 1, 0))
        self.assertEqual({r["name"]: r["n"] for r in d["asked"]}["Not understood"], 1)
        self.assertEqual(d["hours"], {20: 5})                     # 01:55Z is 20:55 local

    def test_conversation_rows(self):
        self.s.ask("help", msgno="9")
        self.s.ask("CAPEMAY", src="W1ABC-9", msgno="4", ack=False)
        self.s.give_up()
        latest, first = self.s.load()["conversations"]
        self.assertEqual((latest["station"], latest["result"], latest["style"]),
                         ("W1ABC-9", "ANZ453", "bad"))
        self.assertEqual(latest["delivery"], f"Never acked · {len(RETRY_GAPS)} sends")
        self.assertEqual(len(first["replies"]), 2)                # HELP is two messages
        self.assertEqual((first["delivery"], first["ack"]), ("Acked", 1))

    def test_filters(self):
        self.s.ask("SANDY", src="KD0AAA-5", msgno="1")
        self.s.ask("SANDY", src="W1ABC-9", msgno="1", ack=False)
        self.s.give_up()
        d = self.s.load(station="kd0aaa")                       # base call, any case
        self.assertEqual([c["station"] for c in d["conversations"]], ["KD0AAA-5"])
        d = self.s.load(never_acked=True)
        self.assertEqual([c["station"] for c in d["conversations"]], ["W1ABC-9"])

    def test_station_wildcards(self):
        for pattern, hits in [("", True), ("kd0", True), ("KD0AAA-5", True), ("KD0AAA-9", False),
                              ("*-5", True), ("*-9", False), ("k?0*", True), ("*AAA*", True),
                              ("AAA*", False), ("KD0AAA-?", True), ("[KD0]*", False)]:
            with self.subTest(pattern=pattern):
                self.assertEqual(station_matches("KD0AAA-5", pattern), hits)

    def test_wildcard_filter(self):
        self.s.ask("SANDY", src="KD0AAA-5", msgno="1")
        self.s.ask("SANDY", src="W1ABC-9", msgno="1")
        self.s.ask("SANDY", src="N2QRS-9", msgno="1")
        d = self.s.load(station="*-9")
        self.assertEqual([c["station"] for c in d["conversations"]], ["N2QRS-9", "W1ABC-9"])

    def test_today_starts_at_local_midnight(self):
        self.s.t = datetime(2026, 12, 12, 4, 59, tzinfo=timezone.utc)   # 23:59 Dec 11 local
        self.s.ask("SANDY", msgno="1")
        self.s.t = datetime(2026, 12, 12, 5, 1, tzinfo=timezone.utc)    # 00:01 Dec 12 local
        self.s.ask("LBI", msgno="2")
        self.assertEqual(self.s.load()["kpi"]["requests"], 1)
        self.assertEqual(self.s.load(range_key="7d")["kpi"]["requests"], 2)

    def test_stations(self):
        self.s.ask("SANDY", src="W1ABC-9", msgno="1")
        self.s.ask("LBI", src="W1ABC-9", msgno="2", ack=False)
        self.s.give_up()
        self.s.ask("HAZ", src="N0TEST-7", msgno="1")
        rows = self.s.load()["stations"]
        self.assertEqual([(r["station"], r["requests"], r["delivered"]) for r in rows],
                         [("W1ABC-9", 2, 0.5), ("N0TEST-7", 1, 1.0)])

    def test_health(self):
        self.s.store.event("start", "marinewx-bot 0.1 as N0BOT-12")
        self.s.store.event("connected", "rotate.aprs2.net:14580")
        self.s.store.event("login", "T2FINLAND")
        reply = self.s.ask("SANDY", msgno="1")[1]
        h = self.s.load()["health"]
        self.assertEqual((h["last"]["kind"], h["login"]["detail"], h["starts"]),
                         ("login", "T2FINLAND", 1))
        self.assertEqual(h["next_msgno"], int(reply.rsplit("{", 1)[1]) % 99999 + 1)
        self.assertEqual(h["nws"]["kind"], "nws")
        self.assertEqual(h["pending"], 0)

    def test_history_from_before_the_events_table(self):
        self.s.ask("SANDY", msgno="1")
        self.s.store.db.execute("DROP TABLE events")
        h = self.s.load()["health"]
        self.assertEqual((h["last"], h["login"], h["starts"]), (None, None, None))
        self.assertIn("No events yet", render(self.s.load(), [], "x.db", 1))

    def test_empty_history(self):
        d = self.s.load()
        self.assertEqual(d["kpi"]["requests"], 0)
        self.assertIn("No requests in this period", render(d, None, "x.db", 0))


class Map(unittest.TestCase):
    def setUp(self):
        self.s = Scene()
        self.shapes = load_shapes()

    def place(self, call, grid, source="APRS-IS"):
        self.s.store.position(call, grid, source)

    def test_shapes_file(self):
        self.assertEqual(sorted(self.shapes["zones"]), ["ANZ338", "ANZ450", "ANZ451", "ANZ452", "ANZ453"])
        self.assertTrue(self.shapes["land"])

    def test_stations_get_grid_distance_and_direction(self):
        self.s.ask("SANDY", src="WB2MNO-7", msgno="1")
        self.s.ask("SANDY", src="W1ABC-9", msgno="1")
        self.place("WB2MNO-7", "FM28nw")
        self.place("W1ABC-9", "FN20vr", "aprs.fi")
        self.place("W1ABC-9", "FM29sj")                         # the latest one counts
        d = self.s.load(bot_grid="fn20VR")
        rows = {r["station"]: r for r in d["stations"]}
        self.assertEqual((rows["WB2MNO-7"]["grid"], rows["WB2MNO-7"]["way"]), ("FM28nw", "SSW"))
        self.assertAlmostEqual(rows["WB2MNO-7"]["km"], 208, delta=3)
        self.assertEqual((rows["W1ABC-9"]["grid"], rows["W1ABC-9"]["source"]), ("FM29sj", "APRS-IS"))
        self.assertEqual(d["where"]["farthest"]["station"], "WB2MNO-7")
        self.assertEqual(d["bot_grid"], "FN20vr")

    def test_station_without_a_position(self):
        self.s.ask("SANDY", src="N0TEST-7", msgno="1")
        d = self.s.load(bot_grid="FN20vr")
        self.assertIsNone(d["stations"][0]["grid"])
        self.assertEqual(d["where"]["unknown"], 1)
        self.assertIn("No position yet", render(d, [], "x.db", 1, self.shapes))

    def test_map_draws_squares_bot_and_hazard_zones(self):
        self.s.ask("SANDY", src="W1ABC-9", msgno="1")
        self.s.ask("HAZ", src="W1ABC-9", msgno="2")
        self.s.ask("HAZ", src="N0FAR-1", msgno="1")
        self.place("W1ABC-9", "FM29sj")
        self.place("N0FAR-1", "EM10aa")                         # Texas: off the map
        svg, outside = render_map(self.s.load(bot_grid="FN20vr"), self.shapes, {"ANZ450"})
        self.assertEqual(outside, 1)
        self.assertEqual(svg.count('class="sq"'), 1)
        self.assertIn("W1ABC-9 · 2", svg)
        self.assertIn('class="bot"', svg)
        self.assertEqual(svg.count('class="zone hz"'), len(self.shapes["zones"]["ANZ450"]))

    def test_stations_in_one_square_share_a_box(self):
        for call in ("N0AAA-1", "N0BBB-2"):
            self.s.ask("SANDY", src=call, msgno="1")
            self.place(call, "FM29sj")
        svg, _ = render_map(self.s.load(), self.shapes)
        self.assertEqual(svg.count('class="sq"'), 1)
        self.assertIn("2 stations · 2", svg)
        self.assertNotIn('class="bot"', svg)                    # no bot grid set

    def test_map_text_is_escaped(self):
        self.s.ask("SANDY", src="N0<B>-1", msgno="1")
        self.place("N0<B>-1", "FM29sj")
        svg, _ = render_map(self.s.load(), self.shapes)
        self.assertNotIn("<B>", svg)

    def test_without_shapes_or_positions_table(self):
        self.s.ask("SANDY", msgno="1")
        self.s.store.db.execute("DROP TABLE positions")
        d = self.s.load(bot_grid="FN20vr")
        self.assertIsNone(d["stations"][0]["grid"])
        self.assertIn("make_map_shapes", render(d, [], "x.db", 1, None))


class Page(unittest.TestCase):
    def test_text_from_the_air_is_escaped(self):
        s = Scene()
        s.ask("<script>alert(1)</script>", src="N0EVIL-1", msgno="1")
        page = render(s.load(), ["<b>x</b>"], "data/<x>.db", 1)
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<b>x</b>", page)

    def test_hazards_from_samples(self):
        now = datetime.fromisoformat(ALERTS["updated"])
        lines = describe_hazards(hazards_by_zone(ALERTS, now), now, TZ)
        self.assertTrue(lines)
        self.assertTrue(all(line.startswith("Gale Watch from Mon") for line in lines), lines)

    def test_hazards_unavailable_is_none_not_an_error(self):
        def down():
            raise OSError("down")
        self.assertIsNone(Hazards(fetch=down).get(NOW, TZ))

    def test_served_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "marinewx.db")
            store = MessageStore(path)
            store.event("login", "T2FINLAND")
            store.received("N0TEST-7", "SANDY", "1", "request")
            store.close()
            # Pin the clock to the sample's time: on the real clock its Gale Watch has expired.
            handler = make_handler(path, TZ, Hazards(fetch=lambda: ALERTS), "FN20vr", load_shapes(),
                                   now=lambda: datetime.fromisoformat(ALERTS["updated"]))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/?range=7d&station=N0TEST") as resp:
                    page = resp.read().decode()
                    self.assertEqual(resp.status, 200)
                    self.assertIn("default-src 'none'", resp.headers["Content-Security-Policy"])
                self.assertIn("Message dashboard", page)
                self.assertIn('class="reload" href="?range=7d&amp;station=N0TEST"', page)
                self.assertIn("N0TEST-7", page)
                self.assertIn("T2FINLAND", page)
                self.assertIn('<svg class="map"', page)
                self.assertIn('class="zone hz"', page)              # sample alerts: Gale Watch
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(base + "/other")
                self.assertEqual(err.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()

    def test_dashboard_cannot_write(self):
        from aprs_marinewx_dashboard import open_db
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "marinewx.db")
            MessageStore(path).close()
            db = open_db(path)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO events (ts, kind) VALUES ('x', 'y')")
            db.close()


if __name__ == "__main__":
    unittest.main()
