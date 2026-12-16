"""Tests for the satellite RF dashboard; no network (map pictures are loaded by browsers only)."""

import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from aprs_marinewx_rf_dashboard import load, load_empty
from aprs_marinewx_rf_db import RFStore, parse_rx_line
from aprs_marinewx_rf_satdashboard import (CSP, STATIC, STATIC_FILES, json_for_html,
                                           make_handler, map_data, render_sat)

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
# Made-up callsigns and position, shaped like the firmware's syslog RX lines.
RX = ("2026-12-13T15:58:52.227362-05:00 N0CALL-10 CA2RXU_LoRa_iGate_4.0.4 "
      "RX / GPS / N0CALL-5 / APSTKI / WIDE1-1 / -51dBm / 11.00dB / -6967Hz / "
      "39.95000N / -74.20000E / 1.5km / via https://aprsconnect.com")
SHAPES = json.loads((Path(__file__).parent / "map_shapes.json").read_text())


def make_db(path, stations=("N0CALL-5",)):
    store = RFStore(path)
    for station in stations:
        record = parse_rx_line(RX.replace("N0CALL-5", station))
        store.db.execute(
            "INSERT INTO packets (ts, station, packet_type, path, rssi_dbm, snr_db, "
            "freq_offset_hz, grid, reported_distance_km) "
            "VALUES (:ts, :station, :packet_type, :path, :rssi_dbm, :snr_db, "
            ":freq_offset_hz, :grid, :reported_distance_km)", record)
    store.db.commit()
    return store


def map_json(page):
    block = re.search(r'<script type="application/json" id="rf-map-data">(.*?)</script>',
                      page, re.S)
    return json.loads(block.group(1))


class MapData(unittest.TestCase):
    def test_grid_boxes_and_callsigns_per_square(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = make_db(str(Path(tmp) / "rf.db"),
                            ["N0CALL-5", "N0CALL-5", "KX0TST-1"])
            d = load(store.db, now=NOW, tz=TZ)
            store.close()
        data = map_data(d, SHAPES, "FN20vh")
        [square] = data["squares"]
        self.assertEqual((square["grid"], square["count"]), ("FM29vw", 3))
        self.assertEqual(square["stations"], [["N0CALL-5", 2], ["KX0TST-1", 1]])
        (south, west), (north, east) = square["box"]
        self.assertAlmostEqual(north - south, 1 / 24)
        self.assertAlmostEqual(east - west, 1 / 12)
        self.assertEqual(data["igate"]["grid"], "FN20vh")
        self.assertEqual(set(data["zones"]), set(SHAPES["zones"]))

    def test_only_grid_squares_reach_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = make_db(str(Path(tmp) / "rf.db"))
            d = load(store.db, now=NOW, tz=TZ)
            store.close()
        page = render_sat(d, None, "data/rf.db", 100, SHAPES)
        data = map_json(page)
        self.assertEqual(set(data), {"squares", "zones", "box", "igate"})
        [square] = data["squares"]
        self.assertEqual(set(square), {"grid", "count", "box", "stations", "more"})
        # Box edges sit on grid-square lines (1/24 degree latitude, 1/12 longitude),
        # so the packet's own position (39.95N 74.2W) can't be read back from them.
        for lat, lon in square["box"]:
            self.assertAlmostEqual(lat * 24, round(lat * 24), places=6)
            self.assertAlmostEqual(lon * 12, round(lon * 12), places=6)
        self.assertNotIn("39.95,", page)
        self.assertNotIn("-74.2,", page)

    def test_more_than_five_callsigns_in_a_square(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = make_db(str(Path(tmp) / "rf.db"),
                            [f"N{i}CALL" for i in range(7)])
            d = load(store.db, now=NOW, tz=TZ)
            store.close()
        [square] = map_data(d, SHAPES, None)["squares"]
        self.assertEqual((len(square["stations"]), square["more"]), (5, 2))


class Page(unittest.TestCase):
    def test_json_block_cannot_be_closed_by_off_air_text(self):
        text = json_for_html({"call": "</script><script>alert(1)</script>&"})
        self.assertNotIn("<", text)
        self.assertNotIn(">", text)
        self.assertNotIn("&", text)
        self.assertEqual(json.loads(text)["call"], "</script><script>alert(1)</script>&")

    def test_page_escapes_and_keeps_shared_sections(self):
        d = dict(load_empty("today", "", TZ), now=NOW)
        d["grid_counts"] = {"FM29vw": 1}
        d["grid_stations"] = {"FM29vw": __import__("collections").Counter(
            {"<script>alert(1)</script>": 1})}
        page = render_sat(d, None, "data/rf.db", 100, SHAPES)
        self.assertNotIn("<script>alert", page)
        self.assertEqual(map_json(page)["squares"][0]["stations"][0][0],
                         "<script>alert(1)</script>")
        for part in ("RF dashboard · satellite", "Stations heard", "Collector status",
                     "/static/leaflet/leaflet.js", "/static/rf_satmap.js",
                     "Esri", "USGS", "<noscript><svg"):
            self.assertIn(part, page)

    def test_no_inline_script_runs(self):
        page = render_sat(dict(load_empty("today", "", TZ), now=NOW), None, "x.db", None, SHAPES)
        for tag in re.findall(r"<script[^>]*>", page):
            self.assertTrue('type="application/json"' in tag or "src=" in tag, tag)


class Server(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "rf.db")
        make_db(self.path).close()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(self.path, TZ, SHAPES))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_page_and_csp_allow_only_this_server_and_tile_hosts(self):
        with urllib.request.urlopen(self.base + "/?range=30d") as response:
            page = response.read().decode()
            csp = response.headers["Content-Security-Policy"]
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(csp, CSP)
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self';", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertIn("https://server.arcgisonline.com", csp)
        self.assertIn("https://basemap.nationalmap.gov", csp)
        self.assertIn("N0CALL-5", page)

    def test_serves_listed_static_files_only(self):
        for url_path, (name, content_type) in STATIC_FILES.items():
            self.assertTrue((STATIC / name).is_file(), name)
            with urllib.request.urlopen(self.base + url_path) as response:
                self.assertEqual(response.headers["Content-Type"], content_type)
                self.assertEqual(response.read(), (STATIC / name).read_bytes())
        for bad in ("/static/leaflet/LICENSE", "/static/../aprs_marinewx_rf_db.py",
                    "/static/%2e%2e/.env", "/data/rf_stats.db"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(self.base + bad)
            self.assertEqual(caught.exception.code, 404, bad)

    def test_missing_database_shows_empty_page(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     make_handler(self.path + ".missing", TZ, SHAPES))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            with urllib.request.urlopen(url) as response:
                self.assertIn("Waiting for first log scan", response.read().decode())
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
