"""Tests for the iGate RF log parser, storage and dashboard; no network."""

import sqlite3
import contextlib
import io
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from aprs_marinewx_rf_dashboard import (load, make_handler, render, render_map,
                                        station_filter)
import aprs_marinewx_rf_db
from aprs_marinewx_rf_db import RFStore, ingest_forever, parse_rx_line

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
# Shaped like the CA2RXU firmware's syslog lines; callsigns and position are made up.
RX = ("2026-12-13T15:58:52.227362-05:00 N0CALL-10 CA2RXU_LoRa_iGate_4.0.4 "
      "RX / GPS / N0CALL-5 / APSTKI / WIDE1-1 / -51dBm / 11.00dB / -6967Hz / "
      "39.95000N / -74.20000E / 1.5km / via https://aprsconnect.com")
TX = ("2026-12-13T15:58:45.915923-05:00 N0CALL-10 CA2RXU_LoRa_iGate_4.0.4 "
      "TX / N0CALL-10>APLRG1,WIDE1-1:=L:.6g;g):a !GLoRa APRS iGate")


class Parser(unittest.TestCase):
    def test_rx_gps_record_and_signed_west_longitude(self):
        packet = parse_rx_line(RX)
        self.assertEqual(packet["ts"], "2026-12-13T20:58:52.227362+00:00")
        self.assertEqual(packet["station"], "N0CALL-5")
        self.assertEqual(packet["packet_type"], "GPS")
        self.assertEqual(packet["path"], "APSTKI, WIDE1-1")
        self.assertEqual((packet["rssi_dbm"], packet["snr_db"], packet["freq_offset_hz"]),
                         (-51, 11, -6967))
        self.assertEqual(packet["reported_distance_km"], 1.5)
        self.assertEqual(packet["grid"], "FM29vw")

    def test_ignore_transmissions_and_keep_unknown_rx_station(self):
        self.assertIsNone(parse_rx_line(TX))
        packet = parse_rx_line("2026-12-13T15:58:52-05:00 host firmware RX / APRS / W1ABC-9 / WIDE1-1")
        self.assertEqual(packet["station"], "W1ABC-9")
        self.assertIsNone(packet["rssi_dbm"])
        self.assertIsNone(packet["grid"])

    def test_hemisphere_parsing_and_filter_wildcards(self):
        packet = parse_rx_line(RX.replace("-74.20000E", "74.20000W"))
        self.assertEqual(packet["grid"], "FM29vw")
        self.assertEqual(station_filter("kd2"), "KD2%")
        self.assertEqual(station_filter("*-5"), "%-5")
        self.assertEqual(station_filter("k?2*"), "K_2%")

    def test_extra_path_hops_do_not_shift_rf_metrics(self):
        packet = parse_rx_line(RX.replace(
            "APSTKI / WIDE1-1 / -51dBm",
            "APSTKI / WIDE1-1 / WIDE2-1 / -51dBm"))
        self.assertEqual(packet["path"], "APSTKI, WIDE1-1, WIDE2-1")
        self.assertEqual((packet["rssi_dbm"], packet["snr_db"], packet["grid"]),
                         (-51, 11, "FM29vw"))


class Storage(unittest.TestCase):
    def test_ingestion_resumes_and_handles_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "lora-igate.log"
            db_path = str(Path(tmp) / "rf.db")
            log.write_text(TX + "\n" + RX + "\n", encoding="utf-8")
            store = RFStore(db_path)
            self.assertEqual(store.ingest_file(str(log), now=lambda: "2026-12-14T03:00:00+00:00"), 1)
            self.assertEqual(store.ingest_file(str(log)), 0)
            with log.open("a", encoding="utf-8") as output:
                output.write(RX.replace("N0CALL-5", "W1ABC-9") + "\n")
            self.assertEqual(store.ingest_file(str(log)), 1)
            log.write_text(RX + "\n", encoding="utf-8")
            self.assertEqual(store.ingest_file(str(log)), 1)
            self.assertEqual(store.db.execute("SELECT count(*) FROM packets").fetchone()[0], 3)
            store.close()

    def test_rename_create_rotation_finishes_rotated_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "lora-igate.log"
            rotated = Path(str(log) + ".1")
            store = RFStore(str(Path(tmp) / "rf.db"))
            log.write_text(RX + "\n", encoding="utf-8")
            self.assertEqual(store.ingest_file(str(log)), 1)
            with log.open("a", encoding="utf-8") as output:
                output.write(RX.replace("N0CALL-5", "W1ABC-9") + "\n")
            log.replace(rotated)
            log.write_text(RX.replace("N0CALL-5", "N0TEST-1") + "\n", encoding="utf-8")
            self.assertEqual(store.ingest_file(str(log)), 2)
            self.assertEqual(store.db.execute("SELECT count(*) FROM packets").fetchone()[0], 3)
            store.close()

    def test_incomplete_tail_waits_for_newline(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "lora-igate.log"
            store = RFStore(str(Path(tmp) / "rf.db"))
            log.write_text(RX, encoding="utf-8")
            self.assertEqual(store.ingest_file(str(log)), 0)
            with log.open("a", encoding="utf-8") as output:
                output.write("\n")
            self.assertEqual(store.ingest_file(str(log)), 1)
            store.close()

    def test_prune_keeps_a_year(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RFStore(str(Path(tmp) / "rf.db"))
            new = parse_rx_line(RX)
            old = dict(new, ts=(NOW - timedelta(days=366)).isoformat(timespec="microseconds"))
            year = dict(new, ts=(NOW - timedelta(days=364)).isoformat(timespec="microseconds"))
            store.db.executemany(
                "INSERT INTO packets (ts, station, packet_type) "
                "VALUES (:ts, :station, :packet_type)", [old, year, new])
            store.db.commit()
            self.assertEqual(store.prune(now=NOW), 1)
            self.assertEqual(store.db.execute("SELECT count(*) FROM packets").fetchone()[0], 2)
            store.close()

    def test_collector_keeps_going_after_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, log = str(Path(tmp) / "rf.db"), Path(tmp) / "lora-igate.log"
            sleeps = []

            def sleep(_):
                sleeps.append(1)
                if len(sleeps) == 1:              # first scan failed: the log appears
                    log.write_text(RX + "\n", encoding="utf-8")
                elif len(sleeps) == 2:
                    raise KeyboardInterrupt       # stop the endless loop

            err = io.StringIO()
            with mock.patch.object(aprs_marinewx_rf_db.time, "sleep", sleep), \
                    contextlib.redirect_stderr(err), self.assertRaises(KeyboardInterrupt):
                ingest_forever(db_path, str(log))
            self.assertIn("FileNotFoundError", err.getvalue())
            self.assertIn("recovered", err.getvalue())
            store = RFStore(db_path)
            self.assertEqual(store.db.execute("SELECT count(*) FROM packets").fetchone()[0], 1)
            self.assertIsNone(store.db.execute(
                "SELECT last_error FROM ingest_state").fetchone()[0])
            store.close()


class Dashboard(unittest.TestCase):
    def make_db(self, path):
        store = RFStore(path)
        record = parse_rx_line(RX)
        store.db.execute(
            "INSERT INTO packets (ts, station, packet_type, path, rssi_dbm, snr_db, "
            "freq_offset_hz, grid, reported_distance_km) "
            "VALUES (:ts, :station, :packet_type, :path, :rssi_dbm, :snr_db, "
            ":freq_offset_hz, :grid, :reported_distance_km)", record)
        store.db.commit()
        return store

    def test_period_summary_and_station_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_db(str(Path(tmp) / "rf.db"))
            d = load(store.db, now=NOW, tz=TZ)
            self.assertEqual((d["kpi"]["packets"], d["kpi"]["stations"]), (1, 1))
            self.assertEqual((d["kpi"]["avg_rssi"], d["kpi"]["avg_snr"]), (-51, 11))
            self.assertEqual(d["grid_counts"], {"FM29vw": 1})
            self.assertEqual(load(store.db, station="W1", now=NOW, tz=TZ)["kpi"]["packets"], 0)
            store.close()

    def test_page_escapes_packet_data_and_map_uses_grid_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_db(str(Path(tmp) / "rf.db"))
            store.db.execute("UPDATE packets SET path = ?", ("<script>alert(1)</script>",))
            d = load(store.db, now=NOW, tz=TZ)
            shapes = json_shapes()
            page = render(d, {"last_error": None, "parsed": 1, "parse_errors": 0},
                          "data/rf.db", 100, shapes)
            self.assertNotIn("<script>", page)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
            svg, outside = render_map(d, shapes)
            self.assertIn("<circle class=\"station\"", svg)
            self.assertIn("FM29vw", svg)
            self.assertEqual(outside, 0)
            store.close()

    def test_collector_status_shows_last_scan_and_goes_stale(self):
        d = load_empty(NOW)
        fresh = {"last_error": None, "parsed": 3, "parse_errors": 0,
                 "updated_ts": (NOW - timedelta(seconds=10)).isoformat()}
        page = render(d, fresh, "data/rf.db", 100)
        self.assertIn("last scan 21:59:50", page)
        stale = dict(fresh, updated_ts=(NOW - timedelta(minutes=10)).isoformat())
        self.assertIn("the collector has stopped", render(d, stale, "data/rf.db", 100))
        never = dict(fresh, updated_ts=None)
        self.assertIn("Waiting for first log scan", render(d, never, "data/rf.db", 100))

    def test_dashboard_is_local_page_with_strict_csp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "rf.db")
            self.make_db(path).close()
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(path, TZ, json_shapes()))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/?range=30d"
                with urllib.request.urlopen(url) as response:
                    page = response.read().decode()
                    self.assertEqual(response.status, 200)
                    self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
                    self.assertIn("RF dashboard", page)
                    self.assertIn("N0CALL-5", page)
            finally:
                server.shutdown()
                server.server_close()

    def test_dashboard_database_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "rf.db")
            store = RFStore(path)
            store.close()
            from aprs_marinewx_rf_dashboard import open_db
            db = open_db(path)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO packets (ts, station, packet_type) VALUES ('x', 'x', 'x')")
            db.close()


def load_empty(now):
    from aprs_marinewx_rf_dashboard import load_empty as empty
    return dict(empty("today", "", TZ), now=now)


def json_shapes():
    import json
    return json.loads((Path(__file__).parent / "map_shapes.json").read_text())


if __name__ == "__main__":
    unittest.main()
