"""
Tests for the APRS bot's message handling. Standard library only, no network:

    python3 -m unittest -v
"""

import json
import sqlite3
import time
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path

from aprs_marinewx_bot import (HELP, RETRY_GAPS, UNAVAILABLE, UNKNOWN, Bot, pack,
                               parse_message, parse_position, server_name, short_period,
                               zone_list)
from aprs_marinewx_grid import distance_bearing, grid_box, grid_center, normalize, to_grid
from aprs_marinewx_db import MessageStore
from aprs_marinewx_lora import APRS_MAX

SAMPLES = Path(__file__).parent / "samples"
ALERTS = json.loads((SAMPLES / "alerts.json").read_text())
BOT = "N0BOT-12"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_bot(**kw):
    clock = Clock()
    defaults = {
        "fetch_forecast": lambda z: (SAMPLES / f"{z.lower()}.txt").read_text(),
        "fetch_hazards": lambda: ALERTS,
        "clock": clock,
        "now": lambda: datetime.fromisoformat(ALERTS["updated"]),
    }
    defaults.update(kw)
    return Bot(BOT, **defaults), clock


def msg(text, src="N0TEST-7", to=BOT, msgno="1"):
    return f"{src}>APRS,TCPIP*,qAC,T2TEST::{to.ljust(9)}:{text}" + (f"{{{msgno}" if msgno else "")


def texts(lines):
    """Message text of each outgoing line, without the message number."""
    return [l.split("::", 1)[1][10:].rsplit("{", 1)[0] for l in lines]


class Parsing(unittest.TestCase):
    def test_message(self):
        self.assertEqual(parse_message(msg("SANDY 2", msgno="42")),
                         ("N0TEST-7", BOT, "SANDY 2", "42"))

    def test_reply_ack_form_and_third_party(self):
        self.assertEqual(parse_message(msg("HAZ", msgno="AB}CD"))[3], "AB")
        rf = f"N0IGT-10>APLRG1,TCPIP*,qAC,T2X:}}N0TEST-7>APRS,TCPIP,N0IGT-10*::{BOT.ljust(9)}:HAZ{{5"
        self.assertEqual(parse_message(rf), ("N0TEST-7", BOT, "HAZ", "5"))

    def test_not_messages(self):
        for line in ["# aprsc 2.1", "N0TEST-7>APRS,TCPIP*:!4012.00N/07400.00W-",
                     "N0TEST-7>APRS,TCPIP*::BLN1MWX  :a bulletin", "garbage"]:
            with self.subTest(line=line):
                p = parse_message(line)
                self.assertTrue(p is None or p[1] != BOT)


class Replies(unittest.TestCase):
    def test_zone_reply_acks_and_answers(self):
        bot, _ = make_bot()
        out = bot.handle_line(msg("sandy", msgno="7"))
        self.assertEqual(out[0], f"{BOT}>APZMWX,TCPIP*::N0TEST-7 :ack7")
        self.assertEqual(texts(out[1:]),
                         ["SandyHk-Manasq GaleWtch fm Mon 1P. NW15-20G25 3-5ft"])

    def test_aliases_and_more_periods(self):
        for cmd in ("ANZ450 3", "450 3", "SANDY 3", "sandy 9"):
            with self.subTest(cmd=cmd):
                bot, _ = make_bot()
                got = texts(bot.handle_line(msg(cmd))[1:])
                self.assertEqual(len(got), 2)
                self.assertEqual(got[1], "Tngt SW5-10 2ft; Sun S5-15G20 2-3ft")

    def test_nyc_is_ny_harbor(self):
        for cmd in ("NYC", "nyc", "NYH"):
            with self.subTest(cmd=cmd):
                bot, _ = make_bot()
                self.assertTrue(texts(bot.handle_line(msg(cmd)))[1].startswith("NYHarbor"))

    def test_hazards_grouped(self):
        bot, _ = make_bot()
        self.assertEqual(texts(bot.handle_line(msg("HAZ"))[1:]),
                         ["ANZ338 GaleWtch fm Mon 4P; ANZ450-453 GaleWtch fm Mon 1P"])

    def test_no_hazards(self):
        bot, _ = make_bot(fetch_hazards=lambda: {"features": []})
        self.assertEqual(texts(bot.handle_line(msg("HAZ"))[1:]),
                         ["No marine hazards in effect, NY Harbor to Cape May"])

    def test_help(self):
        bot, _ = make_bot()
        self.assertEqual(texts(bot.handle_line(msg("?"))[1:]), HELP)

    def test_nws_down(self):
        def boom(*_):
            raise OSError("down")
        bot, _ = make_bot(fetch_forecast=boom, fetch_hazards=boom)
        self.assertEqual(texts(bot.handle_line(msg("SANDY"))[1:]), [UNAVAILABLE])
        bot, _ = make_bot(fetch_hazards=boom)
        self.assertEqual(texts(bot.handle_line(msg("SANDY"))[1:]),
                         ["SandyHk-Manasq Hazards:see NWS. NW15-20G25 3-5ft"])

    def test_every_reply_is_valid_aprs_text(self):
        bot, _ = make_bot()
        for i, cmd in enumerate(["HELP", "HAZ", "NYH 3", "SANDY 3", "LBI 3", "AC 3", "CAPEMAY 3"]):
            for t in texts(bot.handle_line(msg(cmd, src=f"N{i}TEST"))[1:]):
                with self.subTest(cmd=cmd, text=t):
                    self.assertLessEqual(len(t), APRS_MAX)
                    self.assertTrue(t.isascii())
                    self.assertNotRegex(t, r"[|~{]")


class Etiquette(unittest.TestCase):
    def test_retry_of_same_message_is_acked_not_answered_again(self):
        bot, _ = make_bot()
        bot.handle_line(msg("SANDY", msgno="3"))
        again = bot.handle_line(msg("SANDY", msgno="3"))
        self.assertEqual(texts(again), ["ack3"])

    def test_ignores_acks_own_packets_and_other_addressees(self):
        bot, _ = make_bot()
        for line in [msg("ack12", msgno=None), msg("rej3", msgno=None),
                     msg("SANDY", src=BOT), msg("SANDY", to="N0OTHER")]:
            with self.subTest(line=line):
                self.assertEqual(bot.handle_line(line), [])

    def test_unknown_command_reply_is_rare(self):
        bot, clock = make_bot()
        self.assertEqual(texts(bot.handle_line(msg("hello", msgno="1"))[1:]), [UNKNOWN])
        clock.t += 60
        self.assertEqual(texts(bot.handle_line(msg("hello?", msgno="2"))), ["ack2"])

    def test_rate_limit_explains_once_then_stays_quiet(self):
        bot, clock = make_bot()
        replies = []
        for i in range(10):
            clock.t += 5
            replies.append(texts(bot.handle_line(msg("SANDY", msgno=str(i))))[1:])
        self.assertTrue(all(r and r[0].startswith("SandyHk") for r in replies[:6]))
        self.assertEqual(replies[6], ["Limit 6 requests per 5 min. Try again in 5 min"])
        self.assertEqual(replies[7:], [[], [], []])
        clock.t += 400
        self.assertGreater(len(bot.handle_line(msg("SANDY", msgno="99"))), 1)

    def test_help_after_unknown_command(self):
        """The test run that found the silent limit: help must still be answered."""
        bot, clock = make_bot()
        for i, cmd in enumerate(["SANDY", "NYH", "CAPEMAY", "delaware", "help"]):
            clock.t += 20
            out = texts(bot.handle_line(msg(cmd, msgno=str(i))))
        self.assertEqual(out[1:], HELP)

    def test_retries_until_acked(self):
        bot, clock = make_bot()
        reply = bot.handle_line(msg("SANDY"))[1]
        our_no = reply.rsplit("{", 1)[1]
        clock.t += RETRY_GAPS[0]
        self.assertEqual(bot.due_retries(), [reply])               # resent, same number
        bot.handle_line(msg(f"ack{our_no}", msgno=None))
        clock.t += 1000
        self.assertEqual(bot.due_retries(), [])                    # acked: stops

    def test_restart_does_not_reuse_message_numbers(self):
        """Phones ack a reused number as a duplicate and never show the reply."""
        def our_numbers(bot):
            return [bot.handle_line(msg("SANDY", src=f"N{i}A"))[1].rsplit("{", 1)[1]
                    for i in range(3)]
        before = our_numbers(make_bot()[0])
        with mock.patch("aprs_marinewx_bot.time.time", return_value=time.time() + 60):
            after = our_numbers(make_bot()[0])                     # restarted a minute later
        self.assertFalse(set(before) & set(after))

    def test_gives_up_after_three_sends(self):
        bot, clock = make_bot()
        bot.handle_line(msg("SANDY"))
        sends = 1
        for _ in range(10):
            clock.t += max(RETRY_GAPS)
            sends += len(bot.due_retries())
        self.assertEqual(sends, len(RETRY_GAPS))
        self.assertEqual(bot.pending, {})

    def test_caches_nws(self):
        calls = []
        def fetch(z):
            calls.append(z)
            return (SAMPLES / f"{z.lower()}.txt").read_text()
        bot, clock = make_bot(fetch_forecast=fetch)
        bot.handle_line(msg("SANDY", src="N1A"))
        bot.handle_line(msg("SANDY", src="N2B"))
        clock.t += 16 * 60
        bot.handle_line(msg("SANDY", src="N3C"))
        self.assertEqual(calls, ["ANZ450", "ANZ450"])


class History(unittest.TestCase):
    """Every message in and out lands in SQLite, with what it was and how it ended."""

    def setUp(self):
        self.warnings = []
        self.store = MessageStore(":memory:", now=lambda: "2026-12-12T21:43:08+00:00",
                                  warn=self.warnings.append)
        self.bot, self.clock = make_bot(history=self.store)

    def rows(self, where="1"):
        self.store.db.row_factory = sqlite3.Row
        return [dict(r) for r in self.store.db.execute(
            f"SELECT * FROM messages WHERE {where} ORDER BY id")]

    def test_request_ack_and_reply(self):
        reply = self.bot.handle_line(msg("Lbi", msgno="2I"))[1]
        our_no = reply.rsplit("{", 1)[1]
        req, ack, rep = self.rows()
        self.assertEqual((req["dir"], req["kind"], req["text"], req["msgno"], req["result"]),
                         ("rx", "request", "Lbi", "2I", "ANZ451"))
        self.assertEqual((ack["dir"], ack["kind"], ack["text"]), ("tx", "ack", "ack2I"))
        self.assertEqual((rep["dir"], rep["kind"], rep["msgno"], rep["reply_to"], rep["status"]),
                         ("tx", "reply", our_no, req["id"], "pending"))
        self.bot.handle_line(msg(f"ack{our_no}", msgno=None))
        rep = self.rows("kind = 'reply'")[0]
        self.assertEqual((rep["status"], rep["done_at"]), ("acked", "2026-12-12T21:43:08+00:00"))
        self.assertEqual(self.rows("kind = 'ack' AND dir = 'rx'")[0]["text"], f"ack{our_no}")

    def test_results(self):
        for i, cmd in enumerate(["NYC", "help", "HAZ", "what?"]):
            self.bot.handle_line(msg(cmd, msgno=str(i)))
        got = [r["result"] for r in self.rows("kind = 'request'")]
        self.assertEqual(got, ["ANZ338", "help", "haz", "unknown"])

    def test_duplicate_is_logged_but_not_answered(self):
        self.bot.handle_line(msg("SANDY", msgno="7"))
        self.bot.handle_line(msg("SANDY", msgno="7"))
        self.assertEqual([r["kind"] for r in self.rows("dir = 'rx'")], ["request", "duplicate"])
        self.assertEqual(len(self.rows("kind = 'reply'")), 1)

    def test_resends_counted_then_expired(self):
        self.bot.handle_line(msg("SANDY"))
        for _ in range(10):
            self.clock.t += max(RETRY_GAPS)
            self.bot.due_retries()
        rep = self.rows("kind = 'reply'")[0]
        self.assertEqual((rep["sends"], rep["status"]), (len(RETRY_GAPS), "expired"))

    def events(self):
        return [tuple(r) for r in self.store.db.execute(
            "SELECT kind, detail FROM events ORDER BY id")]

    def test_nws_fetches_are_events_and_cache_hits_are_not(self):
        self.bot.handle_line(msg("SANDY", src="N1A"))
        self.bot.handle_line(msg("SANDY", src="N2B"))               # from the cache
        self.assertEqual(self.events(), [("nws", "ANZ450"), ("nws", "alerts")])

    def test_nws_failure_is_an_event(self):
        def down(z):
            raise OSError("down")
        store = MessageStore(":memory:")
        bot, _ = make_bot(fetch_forecast=down, history=store)
        bot.handle_line(msg("SANDY"))
        self.store = store
        self.assertEqual(self.events(), [("nws_failed", "ANZ450: OSError: down")])

    def test_store_event(self):
        self.store.event("login", "T2FINLAND")
        self.store.event("stopped")
        self.assertEqual(self.events(), [("login", "T2FINLAND"), ("stopped", None)])

    def test_server_name(self):
        self.assertEqual(server_name("# logresp N0BOT-12 verified, server T2FINLAND"),
                         "T2FINLAND")

    def test_broken_database_does_not_stop_replies(self):
        self.store.db.close()
        out = self.bot.handle_line(msg("SANDY"))
        self.assertEqual(texts(out)[0], "ack1")
        self.assertTrue(texts(out)[1].startswith("SandyHk"))
        self.assertEqual(len(self.warnings), 1)               # said once, not per message


class Positions(unittest.TestCase):
    """Where users are: read from their beacons, kept only as a grid square."""

    NEWARK = "FN20vr"

    def test_plain_position(self):
        src, lat, lon = parse_position("N0TEST-7>APRS,TCPIP*:!4044.16N/07410.32W-hello")
        self.assertEqual(src, "N0TEST-7")
        self.assertEqual(to_grid(lat, lon), self.NEWARK)

    def test_timestamped_and_third_party(self):
        line = "N0TEST-7>APRS,TCPIP*:@092345z4044.16N/07410.32W>mobile"
        self.assertEqual(to_grid(*parse_position(line)[1:]), self.NEWARK)
        rf = "N0IGT-10>APLRG1,TCPIP*,qAC,T2X:}N0TEST-7>APRS,TCPIP,N0IGT-10*:=4044.16N/07410.32W-"
        self.assertEqual(parse_position(rf)[0], "N0TEST-7")

    def test_compressed_position_from_the_aprs_spec(self):
        _, lat, lon = parse_position("N0TEST-7>APRS:!/5L!!<*e7>7P[")
        self.assertAlmostEqual(lat, 49.5, places=3)
        self.assertAlmostEqual(lon, -72.75, places=3)

    def test_mic_e_position(self):
        _, lat, lon = parse_position("N0TEST-9>404T1V,WIDE1-1:`f&<!!!>/")
        self.assertEqual(to_grid(lat, lon), self.NEWARK)

    def test_not_positions(self):
        for line in [msg("SANDY"), "# keepalive", "N0TEST-7>APRS:>status text",
                     "N0TEST-7>APRS:!garbage", "N0TEST-7>APRS:!0000.00N/00000.00W-",
                     "N0TEST-7>APRS:!9500.00N/07410.32W-"]:
            with self.subTest(line=line):
                self.assertIsNone(parse_position(line))

    def setUp(self):
        self.positions = []
        rec = self
        class Spy:
            def __getattr__(self, name):
                if name == "position":
                    return lambda *a: rec.positions.append(a)
                return lambda *a, **k: None
        self.bot, self.clock = make_bot(history=Spy())

    def beacon(self, src="N0TEST-7", pos="4044.16N/07410.32W"):
        self.bot.handle_line(f"{src}>APRS,TCPIP*:!{pos}-")

    def test_only_users_positions_are_kept_and_only_as_a_grid(self):
        self.beacon()                                            # hasn't used the bot
        self.assertEqual(self.positions, [])
        self.bot.handle_line(msg("SANDY"))
        self.beacon()
        self.assertEqual(self.positions, [("N0TEST-7", self.NEWARK, "APRS-IS")])

    def test_unchanged_grid_is_stored_at_most_every_half_hour(self):
        self.bot.handle_line(msg("SANDY"))
        self.beacon()
        self.clock.t += 60
        self.beacon()                                            # same square, too soon
        self.beacon(pos="4045.00N/07408.00W")                    # moved to another square
        self.clock.t += 31 * 60
        self.beacon(pos="4045.00N/07408.00W")                    # same square, half hour on
        self.assertEqual([p[1] for p in self.positions], ["FN20vr", "FN20ws", "FN20ws"])

    def test_filter_follows_users(self):
        self.assertEqual(self.bot.aprs_filter(), f"g/{BOT}")
        self.bot.handle_line(msg("SANDY", src="W1ABC-9"))
        self.assertTrue(self.bot.filter_changed)
        self.clock.t += 1
        self.bot.handle_line(msg("HAZ", src="N0TEST-7", msgno="2"))
        self.assertEqual(self.bot.aprs_filter(), f"g/{BOT} b/N0TEST-7/W1ABC-9")

    def test_users_restored_from_history(self):
        store = MessageStore(":memory:")
        store.received("W1ABC-9", "SANDY", "1", "request")
        store.received("N0TEST-7", "HAZ", "2", "request")
        bot, _ = make_bot(history=store)
        self.assertEqual(bot.aprs_filter(), f"g/{BOT} b/N0TEST-7/W1ABC-9")
        self.assertFalse(bot.filter_changed)

    def test_aprsfi_lookup_once_for_a_user_without_a_position(self):
        asked = []
        def lookup(call):
            asked.append(call)
            return 39.38, -74.43
        self.bot.lookup_position = lookup
        self.bot.handle_line(msg("SANDY", src="W1ABC-9"))
        self.bot.do_lookups()
        self.bot.handle_line(msg("HAZ", src="W1ABC-9", msgno="2"))
        self.bot.do_lookups()
        self.assertEqual(asked, ["W1ABC-9"])
        self.assertEqual(self.positions, [("W1ABC-9", "FM29sj", "aprs.fi")])

    def test_failed_lookup_does_not_stop_the_bot(self):
        def down(call):
            raise OSError("down")
        self.bot.lookup_position = down
        out = self.bot.handle_line(msg("SANDY", src="W1ABC-9"))
        self.bot.do_lookups()
        self.assertEqual(texts(out)[0], "ack1")
        self.assertEqual(self.positions, [])

    def test_positions_table(self):
        store = MessageStore(":memory:")
        store.position("N0TEST-7", "FN20vr", "APRS-IS")
        self.assertEqual(store.db.execute("SELECT station, grid, source FROM positions").fetchall(),
                         [("N0TEST-7", "FN20vr", "APRS-IS")])
        with self.assertRaises(sqlite3.IntegrityError):         # a grid, never coordinates
            store.db.execute("INSERT INTO positions (ts, station, grid, source) "
                             "VALUES ('x', 'N0TEST-7', '40.7361,-74.1722', 'x')")


class Grid(unittest.TestCase):
    def test_grid_squares(self):
        self.assertEqual(to_grid(40.736, -74.172), "FN20vr")
        self.assertEqual(to_grid(39.38, -74.43), "FM29sj")
        self.assertEqual(normalize("fn20VR"), "FN20vr")
        self.assertIsNone(normalize("40.7,-74.1"))
        s, w, n, e = grid_box("FN20vr")
        self.assertTrue(s <= 40.736 < n and w <= -74.172 < e)
        self.assertEqual(grid_box("FN20"), (40, -76, 41, -74))

    def test_distance_and_bearing(self):
        km, way = distance_bearing(*grid_center("FN20vr"), *grid_center("FM28nw"))
        self.assertAlmostEqual(km, 208, delta=3)
        self.assertEqual(way, "SSW")


class Helpers(unittest.TestCase):
    def test_pack(self):
        self.assertEqual(pack(["a" * 40, "b" * 20, "c" * 10]), ["a" * 40 + "; " + "b" * 20, "c" * 10])

    def test_short_period_and_zone_list(self):
        self.assertEqual([short_period(p) for p in ["Today", "Tonight", "Sun Night", "Mon"]],
                         ["Tdy", "Tngt", "SunNt", "Mon"])
        self.assertEqual(zone_list(["ANZ453", "ANZ338", "ANZ450", "ANZ451"]), "ANZ338,450-451,453")


if __name__ == "__main__":
    unittest.main()
