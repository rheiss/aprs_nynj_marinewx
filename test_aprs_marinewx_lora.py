"""
Tests for the RF bulletin text. Standard library only, no network:

    python3 -m unittest -v

Each wording case below is phrasing NWS really uses. Add a case whenever a new
wording turns up, especially one that was shortened wrongly.
"""

import json
import unittest
from datetime import datetime
from pathlib import Path

from aprs_marinewx_discord import parse_zone_forecast
from aprs_marinewx_lora import (APRS_MAX, ZONES, abbreviate_event, build_bulletins,
                                bulletin_text, hazards_by_zone, wind_seas)

SAMPLES = Path(__file__).parent / "samples"
NOW = datetime.fromisoformat("2026-12-12T12:00:00-05:00")   # a Saturday


def alert(event, onset=None, ends=None, zones=("ANZ450",), status="Actual",
          message_type="Alert", vtec=None):
    return {"properties": {
        "event": event, "status": status, "messageType": message_type,
        "onset": onset, "ends": ends, "geocode": {"UGC": list(zones)},
        "parameters": {"VTEC": [vtec] if vtec else []},
    }}


def events(*features):
    return hazards_by_zone({"features": list(features)}, NOW).get("ANZ450", [])


class WindSeas(unittest.TestCase):
    CASES = [
        ("NW winds 15 to 20 kt with gusts up to 25 kt, becoming W 5 to 10 kt. "
         "Seas 3 to 5 ft, subsiding to 2 to 3 ft this afternoon. "
         "Wave Detail: NW 3 ft at 4 seconds.", ["NW15-20G25", "3-5ft"]),
        # Conditions that get worse: report the worst, not the first number.
        ("NW winds 10 to 15 kt, increasing to 25 to 30 kt with gusts up to 40 kt in the "
         "afternoon. Seas 3 to 5 ft, building to 8 to 11 ft.", ["NW10-30G40", "3-11ft"]),
        ("Winds light and variable. Seas 2 ft or less.", ["LtVrb", "2ft"]),
        ("E to SE winds 5 to 10 kt. Waves 1 ft or less.", ["E5-10", "1ft"]),
        ("N winds 5 kt or less. Seas around 2 ft.", ["N5", "2ft"]),
        ("Variable winds less than 10 kt. Seas 1 foot or less.", ["VRB10", "1ft"]),
        ("NW winds 20 kt, diminishing to 10 kt. Seas 4 ft.", ["NW20", "4ft"]),
        # Can't read it: say so rather than guess.
        ("Winds strong and gusty. Seas very rough.", ["see NWS"]),
        ("Rain likely.", ["see NWS"]),
    ]

    def test_cases(self):
        for text, want in self.CASES:
            with self.subTest(text=text[:50]):
                self.assertEqual(wind_seas(text), want)


class Hazards(unittest.TestCase):
    def test_tropical_storm_is_not_storm_warning(self):
        self.assertEqual(abbreviate_event("Tropical Storm Warning"), "TROP STORM WRN")
        self.assertEqual(abbreviate_event("Storm Warning"), "STORM WRN")

    def test_unknown_event_is_named_not_guessed(self):
        self.assertEqual(abbreviate_event("Ashfall Advisory"), "AshfallAdv")
        self.assertEqual(abbreviate_event("Sneaker Wave Warning"), "SNEAKER WAVE WRN")

    def test_cancelled_expired_and_test_alerts_are_dropped(self):
        self.assertEqual(events(
            alert("Gale Warning", message_type="Cancel"),
            alert("Gale Warning", vtec="/O.CAN.KPHI.GL.W.0001.000000T0000Z-261212T2300Z/"),
            alert("Small Craft Advisory", vtec="/O.EXP.KPHI.SC.Y.0001.000000T0000Z-261212T1600Z/"),
            alert("Small Craft Advisory", ends="2026-12-12T11:00:00-05:00"),   # ended at 11 AM
            alert("Gale Warning", status="Test"),
        ), [])

    def test_most_severe_first(self):
        got = [h["event"] for h in events(
            alert("Small Craft Advisory"), alert("Gale Watch"), alert("Storm Warning"))]
        self.assertEqual(got, ["Storm Warning", "Gale Watch", "Small Craft Advisory"])

    def test_times(self):
        fc = {"headlines": [], "periods": [("Today", "NW winds 10 kt. Seas 2 ft.")]}
        cases = [
            (alert("Small Craft Advisory", "2026-12-12T06:00:00-05:00",
                   "2026-12-12T18:00:00-05:00"), "SCA til 6P"),
            (alert("Small Craft Advisory", "2026-12-12T06:00:00-05:00",
                   "2026-12-15T06:00:00-05:00"), "SCA til Tue 6A"),
            (alert("Small Craft Advisory", "2026-12-12T18:00:00-05:00",
                   "2026-12-13T06:00:00-05:00"), "SCA fm 6P"),
            (alert("Gale Watch", "2026-12-14T13:00:00-05:00",
                   "2026-12-15T03:00:00-05:00"), "GaleWtch fm Mon 1P"),
            (alert("Gale Warning", "2026-12-12T06:00:00-05:00",
                   "2026-12-12T23:30:00-05:00"), "GALE WRN til 1130P"),
            (alert("Hurricane Warning", "2026-12-12T06:00:00-05:00", None), "HURRICANE WRN"),
        ]
        for feature, want in cases:
            with self.subTest(want=want):
                text = bulletin_text("ANZ450", fc, events(feature), NOW)
                self.assertEqual(text, f"SandyHk-Manasq {want}. NW10 2ft")

    def test_alerts_lookup_failed(self):
        fc = {"headlines": ["Small craft advisory in effect"], "periods": [("Today", "Seas 2 ft.")]}
        self.assertEqual(bulletin_text("ANZ450", fc, None, NOW),
                         "SandyHk-Manasq Hazards:see NWS. 2ft")


class Length(unittest.TestCase):
    def test_drops_whole_items_never_cuts_a_number(self):
        fc = {"headlines": [], "periods": [("Today",
              "NW winds 25 to 30 kt with gusts up to 40 kt. Seas 8 to 11 ft.")]}
        hz = events(
            alert("Tropical Storm Warning", "2026-12-12T06:00:00-05:00", "2026-12-14T06:00:00-05:00"),
            alert("Storm Surge Warning", "2026-12-12T06:00:00-05:00", "2026-12-14T06:00:00-05:00"),
            alert("Hurricane Watch", "2026-12-13T06:00:00-05:00", "2026-12-14T06:00:00-05:00"),
            alert("Small Craft Advisory", "2026-12-12T06:00:00-05:00", "2026-12-14T06:00:00-05:00"))
        text = bulletin_text("ANZ453", fc, hz, NOW)
        self.assertLessEqual(len(text), APRS_MAX)
        self.assertTrue(text.startswith("GrtEgg-CapeMay TROP STORM WRN til Mon 6A;"), text)
        self.assertNotIn("~", text)
        for token in text.replace(";", " ").replace(".", " ").split()[1:]:
            self.assertNotRegex(token, r"^\d+-?$")   # no dangling '3' or '10-'


class Samples(unittest.TestCase):
    """The saved NWS files and alerts from 2026-12-12, end to end."""

    def test_samples(self):
        alerts = json.loads((SAMPLES / "alerts.json").read_text())
        now = datetime.fromisoformat(alerts["updated"])
        fetch = lambda z: (SAMPLES / f"{z.lower()}.txt").read_text()  # noqa: E731
        bulletins = build_bulletins(fetch, alerts, now)
        self.assertEqual(len(bulletins), len(ZONES))
        for b in bulletins:
            text = b[11:]
            self.assertLessEqual(len(text), APRS_MAX)
            self.assertTrue(text.isascii())
        self.assertEqual(bulletins[1],
                         ":BLN2MWX  :SandyHk-Manasq GaleWtch fm Mon 1P. NW15-20G25 3-5ft")
        # The forecast text still says SCA until 11 AM, but the saved alerts were
        # taken at noon, after it ended: it must not be sent.
        self.assertTrue(all("SCA" not in b for b in bulletins))

    def test_every_sample_parses(self):
        for f in sorted(SAMPLES.glob("anz*.txt")):
            with self.subTest(file=f.name):
                fc = parse_zone_forecast(f.read_text())
                self.assertTrue(fc["periods"])
                self.assertNotEqual(wind_seas(fc["periods"][0][1]), ["see NWS"])


if __name__ == "__main__":
    unittest.main()
