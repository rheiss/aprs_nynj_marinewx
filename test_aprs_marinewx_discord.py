"""
Tests for the Discord embeds: hazards from NWS alerts, and the beach-hazards embed.
Standard library only, no network:

    python3 -m unittest -v
"""

import json
import unittest
from datetime import datetime
from pathlib import Path

from aprs_marinewx_discord import (COLOR_ADVISORY, COLOR_ERROR, COLOR_NORMAL, COLOR_WARNING,
                                   ZONES, beach_embed, build_all_embeds, build_embed,
                                   describe_hazard, hazards_by_zone, parse_zone_forecast)

SAMPLES = Path(__file__).parent / "samples"
ALERTS = json.loads((SAMPLES / "alerts.json").read_text())
NOW = datetime.fromisoformat("2026-12-12T12:00:00-05:00")   # a Saturday
FC = parse_zone_forecast((SAMPLES / "anz450.txt").read_text())


def alert(event, onset=None, ends=None, zones=("ANZ450",)):
    return {"properties": {"event": event, "status": "Actual", "messageType": "Alert",
                           "onset": onset, "ends": ends, "geocode": {"UGC": list(zones)},
                           "parameters": {}}}


def by_zone(*features):
    return hazards_by_zone({"features": list(features)}, NOW)


class Describe(unittest.TestCase):
    def test_times(self):
        cases = [
            (("2026-12-12T06:00:00-05:00", "2026-12-12T18:00:00-05:00"), "SCA until 6 PM"),
            (("2026-12-12T06:00:00-05:00", "2026-12-15T06:00:00-05:00"), "SCA until Tue 6 AM"),
            (("2026-12-14T13:00:00-05:00", "2026-12-15T03:00:00-05:00"),
             "SCA from Mon 1 PM until Tue 3 AM"),
            (("2026-12-12T06:00:00-05:00", "2026-12-12T23:30:00-05:00"), "SCA until 11:30 PM"),
            (("2026-12-12T06:00:00-05:00", None), "SCA in effect"),
        ]
        for (onset, ends), want in cases:
            with self.subTest(want=want):
                hz = by_zone(alert("SCA", onset, ends))["ANZ450"][0]
                self.assertEqual(describe_hazard(hz, NOW), want)


class MarineEmbed(unittest.TestCase):
    def test_warning_is_red(self):
        hz = by_zone(alert("Gale Warning", "2026-12-12T06:00:00-05:00", "2026-12-12T18:00:00-05:00"),
                     alert("Small Craft Advisory", "2026-12-12T06:00:00-05:00", None))["ANZ450"]
        e = build_embed("ANZ450", "Sandy Hook", FC, 2, hz, NOW)
        self.assertEqual(e["color"], COLOR_WARNING)
        self.assertTrue(e["description"].startswith(
            "🔴 **Gale Warning until 6 PM**\n🟠 **Small Craft Advisory in effect**\n\n**Today:**"))

    def test_watch_is_orange_and_no_hazards_is_blue(self):
        hz = by_zone(alert("Gale Watch", "2026-12-14T13:00:00-05:00", None))["ANZ450"]
        self.assertEqual(build_embed("ANZ450", "x", FC, 2, hz, NOW)["color"], COLOR_ADVISORY)
        e = build_embed("ANZ450", "x", FC, 2, [], NOW)
        self.assertEqual(e["color"], COLOR_NORMAL)
        self.assertTrue(e["description"].startswith("**Today:**"))
        self.assertNotIn("advisory", e["description"].lower())   # headline text not used

    def test_alerts_unavailable_falls_back_to_headlines_marked(self):
        e = build_embed("ANZ450", "x", FC, 2, None, NOW)
        self.assertIn("Small craft advisory in effect until 11 AM", e["description"])
        self.assertIn("NWS alerts unavailable", e["description"])


class Beaches(unittest.TestCase):
    def test_grouped_and_filtered(self):
        hz = by_zone(
            alert("Rip Current Statement", "2026-12-12T06:00:00-05:00", "2026-12-12T20:00:00-05:00",
                  zones=("NJZ026", "NJZ025")),
            alert("Wind Advisory", "2026-12-12T06:00:00-05:00", "2026-12-12T20:00:00-05:00",
                  zones=("NJZ014",)),                               # not a beach hazard
            alert("Coastal Flood Warning", "2026-12-12T18:00:00-05:00", "2026-12-13T02:00:00-05:00",
                  zones=("NJZ024",)))
        e = beach_embed(hz, NOW)
        self.assertEqual(e["color"], COLOR_WARNING)
        self.assertEqual(e["description"],
                         "🟠 **Rip Current Statement until 8 PM**\nCoastal Ocean, Coastal Atlantic\n"
                         "🔴 **Coastal Flood Warning from 6 PM until Sun 2 AM**\nAtlantic Coastal Cape May")
        self.assertNotIn("Wind", e["description"])

    def test_none_and_unavailable(self):
        self.assertEqual(beach_embed({}, NOW)["color"], COLOR_NORMAL)
        self.assertIn("No rip current", beach_embed({}, NOW)["description"])
        self.assertEqual(beach_embed(None, NOW)["color"], COLOR_ERROR)


class WholeMessage(unittest.TestCase):
    def fetch(self, z):
        return (SAMPLES / f"{z.lower()}.txt").read_text()

    def test_samples(self):
        now = datetime.fromisoformat(ALERTS["updated"])
        embeds, failures = build_all_embeds(2, self.fetch, lambda: ALERTS, now)
        self.assertEqual((len(embeds), failures), (len(ZONES) + 1, 0))
        self.assertEqual(embeds[-1]["title"], "Beaches: Sandy Hook → Cape May")
        sandy = embeds[1]["description"]
        self.assertTrue(sandy.startswith("🟠 **Gale Watch from Mon 1 PM until Tue 3 AM**"))
        # The forecast text still says SCA until 11 AM; at noon it has ended.
        self.assertNotIn("mall craft", sandy)
        self.assertLessEqual(sum(len(e["title"]) + len(e["description"]) for e in embeds), 6000)

    def test_alerts_down(self):
        def boom():
            raise OSError("down")
        embeds, failures = build_all_embeds(2, self.fetch, boom, NOW)
        self.assertEqual(failures, 0)
        self.assertIn("NWS alerts unavailable", embeds[1]["description"])
        self.assertEqual(embeds[-1]["color"], COLOR_ERROR)


if __name__ == "__main__":
    unittest.main()
