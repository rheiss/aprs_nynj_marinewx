"""
Tests for the Discord embeds: hazards from NWS alerts, and the beach-hazards embed.
Standard library only, no network:

    python3 -m unittest -v
"""

import json
import sys
import unittest
from datetime import datetime
from pathlib import Path

from aprs_marinewx_discord import (COLOR_ADVISORY, COLOR_ERROR, COLOR_NORMAL, COLOR_WARNING,
                                   ZONES, beach_embed, build_all_embeds, build_embed,
                                   describe_hazard, hazards_by_zone, parse_zone_forecast,
                                   post_to_all, webhook_urls)

import aprs_marinewx_discord

SAMPLES = Path(__file__).parent / "samples"


def setUpModule():
    aprs_marinewx_discord.RETRY_WAIT = 0     # don't really wait between retries in tests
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
        embeds, failures, alerts_ok = build_all_embeds(2, self.fetch, lambda: ALERTS, now)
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
        embeds, failures, alerts_ok = build_all_embeds(2, self.fetch, boom, NOW)
        self.assertFalse(alerts_ok)
        self.assertEqual(failures, 0)
        self.assertIn("NWS alerts unavailable", embeds[1]["description"])
        self.assertEqual(embeds[-1]["color"], COLOR_ERROR)


A = "https://discord.com/api/webhooks/1/aaa"
B = "https://discord.com/api/webhooks/2/bbb"
C = "https://discord.com/api/webhooks/3/ccc"


class Webhooks(unittest.TestCase):
    def test_single_still_works(self):
        self.assertEqual(webhook_urls({"DISCORD_WEBHOOK_URL": A}), [A])

    def test_list_separators_and_duplicates(self):
        env = {"DISCORD_WEBHOOK_URLS": f" {A}, {B}\n{C} {A} ", "DISCORD_WEBHOOK_URL": B}
        self.assertEqual(webhook_urls(env), [A, B, C])

    def test_none(self):
        self.assertEqual(webhook_urls({"DISCORD_WEBHOOK_URLS": "  ", "DISCORD_WEBHOOK_URL": ""}), [])

    def test_one_failure_does_not_stop_the_rest_and_hides_the_url(self):
        sent = []

        def post(url, embeds):
            if url == B:
                raise ValueError(f"unknown url type: {url!r}")
            sent.append(url)

        failed = post_to_all([A, B, C], [{"title": "x"}], post)
        self.assertEqual(sent, [A, C])
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0].startswith("webhook #2 failed: ValueError"))
        self.assertNotIn("bbb", failed[0])


class AgainstFakeDiscord(unittest.TestCase):
    """Real HTTP posts to fake_discord.py on a free local port."""

    def setUp(self):
        from fake_discord import FakeDiscord
        self.fake = FakeDiscord(fail=[2], rate_limit=[3], quiet=True)
        self.fake.start(port=0)
        self.addCleanup(self.fake.stop)

    def test_whole_message_to_three_webhooks(self):
        now = datetime.fromisoformat(ALERTS["updated"])
        fetch = lambda z: (SAMPLES / f"{z.lower()}.txt").read_text()  # noqa: E731
        embeds, _, _ = build_all_embeds(2, fetch, lambda: ALERTS, now)
        failed = post_to_all([self.fake.url(1), self.fake.url(2), self.fake.url(3)], embeds)
        self.assertEqual([h for h, _ in self.fake.received], ["1"])
        self.assertEqual(len(self.fake.received[0][1]["embeds"]), len(ZONES) + 1)
        self.assertEqual(len(failed), 2)
        self.assertIn("#2 failed", failed[0])
        self.assertIn("Unknown Webhook", failed[0])
        self.assertIn("#3 failed", failed[1])
        self.assertIn("429", failed[1])
        self.assertTrue(all("127.0.0.1" not in f for f in failed))   # URL never shown

    def test_message_over_discord_limits_is_rejected(self):
        too_big = [{"title": f"t{i}", "description": "x" * 1000} for i in range(7)]
        failed = post_to_all([self.fake.url(1)], too_big)
        self.assertEqual(len(failed), 1)
        self.assertIn("HTTP 400", failed[0])
        self.assertIn("max 6000", failed[0])


class Limits(unittest.TestCase):
    def test_check_limits(self):
        from fake_discord import check_limits
        self.assertEqual(check_limits({"content": "hi", "embeds": [{"title": "a"}]}), [])
        self.assertIn("11 embeds (max 10)", check_limits({"embeds": [{}] * 11}))
        self.assertIn("embed 1: title over 256 characters", check_limits({"embeds": [{"title": "x" * 257}]}))
        self.assertIn("empty message", check_limits({}))


class Logging(unittest.TestCase):
    def capture(self, fmt="text", level="DEBUG"):
        import io
        from aprs_marinewx_discord import setup_logging
        buf = io.StringIO()
        setup_logging(level, fmt, buf)
        self.addCleanup(setup_logging, "WARNING", "text")
        return buf

    def test_text_line_has_time_level_and_fields(self):
        import logging
        buf = self.capture()
        logging.getLogger("marinewx.discord").info("posted", extra={"fields": {"webhook": 1, "seconds": 0.3}})
        self.assertRegex(buf.getvalue(),
                         r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d INFO  marinewx.discord posted webhook=1 seconds=0.3\n$")

    def test_text_values_with_quotes_stay_parseable(self):
        import logging
        buf = self.capture()
        logging.getLogger("marinewx.discord").error("x", extra={"fields": {"error": 'HTTP 404: {"code": 1}'}})
        self.assertIn('error="HTTP 404: {\\"code\\": 1}"', buf.getvalue())

    def test_json_lines(self):
        import logging
        buf = self.capture("json")
        logging.getLogger("marinewx.discord").warning("alerts failed", extra={"fields": {"error": "down"}})
        rec = json.loads(buf.getvalue())
        self.assertEqual((rec["level"], rec["msg"], rec["error"]), ("WARNING", "alerts failed", "down"))
        self.assertIn("time", rec)

    def test_webhook_urls_never_reach_the_log(self):
        import logging
        buf = self.capture()
        lg = logging.getLogger("marinewx.discord")
        lg.error("oops %s", A)
        try:
            raise ValueError(f"bad url {B}")
        except ValueError:
            lg.exception("crashed")
        out = buf.getvalue()
        self.assertNotIn("aaa", out)
        self.assertNotIn("bbb", out)
        self.assertEqual(out.count("<webhook>"), 2)

    def test_post_to_all_logs_each_webhook(self):
        def post(url, embeds):
            if url == B:
                raise RuntimeError("Discord returned HTTP 404: Unknown Webhook")
        with self.assertLogs("marinewx.discord", "INFO") as cm:
            post_to_all([A, B], [], post)
        self.assertEqual([r.getMessage() for r in cm.records], ["posted", "post failed"])
        self.assertEqual(cm.records[1].fields["webhook"], 2)
        self.assertEqual(cm.records[1].levelname, "ERROR")

    def test_whole_run_summary(self):
        """The script end to end: logs on stderr, exit code, nothing secret."""
        import os
        import subprocess
        from fake_discord import FakeDiscord
        fake = FakeDiscord(fail=[2], quiet=True)
        fake.start(port=0)
        self.addCleanup(fake.stop)
        env = {**os.environ, "DISCORD_WEBHOOK_URL": "", "LOG_FORMAT": "json", "LOG_LEVEL": "INFO",
               "DISCORD_WEBHOOK_URLS": f"{fake.url(1)} {fake.url(2)}"}
        r = subprocess.run([sys.executable, "aprs_marinewx_discord.py", "--samples", str(SAMPLES)],
                           cwd=Path(__file__).parent, env=env, capture_output=True, text=True, timeout=60)
        lines = [json.loads(l) for l in r.stderr.splitlines()]
        self.assertEqual([l["msg"] for l in lines],
                         ["run started", "built", "posted", "post failed", "run finished"])
        self.assertEqual((lines[-1]["result"], lines[-1]["exit"], r.returncode), ("partial", 1, 1))
        self.assertEqual(lines[1]["zones_ok"], 5)
        self.assertNotIn("/api/webhooks/", r.stderr)


class Retry(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def flaky(self, fail_times):
        def fetch(z):
            self.calls.append(z)
            if self.calls.count(z) <= fail_times.get(z, 0):
                raise TimeoutError("The read operation timed out")
            return (SAMPLES / f"{z.lower()}.txt").read_text()
        return fetch

    def test_one_timeout_is_retried_and_the_zone_survives(self):
        with self.assertLogs("marinewx.discord", "WARNING") as cm:
            embeds, failures, alerts_ok = build_all_embeds(
                2, self.flaky({"ANZ453": 1}), lambda: ALERTS, NOW)
        self.assertEqual((failures, alerts_ok), (0, True))
        self.assertEqual(self.calls.count("ANZ453"), 2)
        self.assertTrue(embeds[4]["title"].startswith("Great Egg Inlet"))
        self.assertNotEqual(embeds[4]["color"], COLOR_ERROR)
        self.assertEqual([r.getMessage() for r in cm.records], ["NWS fetch failed, retrying"])
        self.assertEqual(cm.records[0].fields["zone"], "ANZ453")

    def test_two_failures_give_up_with_error_embed(self):
        embeds, failures, _ = build_all_embeds(2, self.flaky({"ANZ453": 2}), lambda: ALERTS, NOW)
        self.assertEqual(failures, 1)
        self.assertEqual(self.calls.count("ANZ453"), 2)               # tried twice, no more
        self.assertEqual(embeds[4]["color"], COLOR_ERROR)

    def test_alerts_retried(self):
        tries = []
        def alerts():
            tries.append(1)
            if len(tries) == 1:
                raise TimeoutError("slow")
            return ALERTS
        _, _, alerts_ok = build_all_embeds(2, self.flaky({}), alerts, NOW)
        self.assertTrue(alerts_ok)
        self.assertEqual(len(tries), 2)


class RunResult(unittest.TestCase):
    """main(): 'ok' only when everything worked; 'degraded' when something is missing
    from a post that still went out (exit 0); webhook failures exit 1."""

    def run_main(self, missing_zone=None, fail_webhook=False):
        import io
        import os
        import shutil
        import tempfile
        from unittest import mock
        from fake_discord import FakeDiscord
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        for f in SAMPLES.iterdir():
            if f.name != f"{(missing_zone or '').lower()}.txt":
                shutil.copy(f, tmp)
        fake = FakeDiscord(fail=[1] if fail_webhook else [], quiet=True)
        fake.start(port=0)
        self.addCleanup(fake.stop)
        err = io.StringIO()
        env = {"DISCORD_WEBHOOK_URL": fake.url(1), "DISCORD_WEBHOOK_URLS": "",
               "LOG_FORMAT": "json", "LOG_LEVEL": "INFO"}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stderr", err), \
             mock.patch("sys.argv", ["x", "--samples", str(tmp)]):
            code = aprs_marinewx_discord.main()
        self.addCleanup(aprs_marinewx_discord.setup_logging, "WARNING", "text")
        last = json.loads(err.getvalue().splitlines()[-1])
        return code, last

    def test_ok(self):
        code, last = self.run_main()
        self.assertEqual((code, last["result"], last["level"]), (0, "ok", "INFO"))

    def test_degraded_when_a_zone_is_missing(self):
        code, last = self.run_main(missing_zone="ANZ453")
        self.assertEqual((code, last["result"], last["level"], last["zones_failed"]),
                         (0, "degraded", "WARNING", 1))

    def test_webhook_failure_exits_1(self):
        code, last = self.run_main(fail_webhook=True)
        self.assertEqual((code, last["result"], last["level"]), (1, "all webhooks failed", "ERROR"))


if __name__ == "__main__":
    unittest.main()
