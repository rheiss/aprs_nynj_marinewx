"""SQLite storage and syslog ingestion for the LoRa iGate RF dashboard."""

from __future__ import annotations

import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aprs_marinewx_grid import to_grid

SCHEMA = """
CREATE TABLE IF NOT EXISTS packets (
    id                   INTEGER PRIMARY KEY,
    ts                   TEXT NOT NULL,
    station              TEXT NOT NULL,
    packet_type          TEXT NOT NULL,
    path                 TEXT,
    rssi_dbm             REAL,
    snr_db               REAL,
    freq_offset_hz       REAL,
    grid                 TEXT CHECK (grid IS NULL OR length(grid) = 6),
    reported_distance_km REAL
);
CREATE INDEX IF NOT EXISTS packets_ts ON packets (ts);
CREATE INDEX IF NOT EXISTS packets_station_ts ON packets (station, ts);
CREATE TABLE IF NOT EXISTS ingest_state (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    device       INTEGER,
    inode        INTEGER,
    offset       INTEGER NOT NULL DEFAULT 0,
    parsed       INTEGER NOT NULL DEFAULT 0,
    parse_errors INTEGER NOT NULL DEFAULT 0,
    updated_ts   TEXT,
    last_error   TEXT
);
INSERT OR IGNORE INTO ingest_state (id) VALUES (1);
"""

KEEP_DAYS = 365          # packets older than this are deleted
PRUNE_EVERY = 3600       # seconds between deletions of old packets

NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
STATION = re.compile(r"^[A-Z0-9]{1,6}(?:-[0-9]{1,2})?$")
MEASURE = re.compile(rf"^({NUMBER})\s*(dBm|dB|Hz|km)$", re.IGNORECASE)
COORD = re.compile(rf"^({NUMBER})\s*([NSEW])$", re.IGNORECASE)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _timestamp(value: str) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _measure(value: str, unit: str) -> float | None:
    match = MEASURE.fullmatch(value.strip())
    if not match or match.group(2).lower() != unit.lower():
        return None
    return float(match.group(1))


def _coordinate(value: str, axis: str) -> float | None:
    match = COORD.fullmatch(value.strip())
    if not match:
        return None
    number, hemisphere = match.groups()
    hemisphere = hemisphere.upper()
    if (axis == "lat" and hemisphere not in ("N", "S")
            or axis == "lon" and hemisphere not in ("E", "W")):
        return None
    value = float(number)
    negative_hemisphere = hemisphere in ("S", "W")
    # Keep an explicit negative sign authoritative; the sample firmware log
    # writes western longitudes with a minus sign but an "E" suffix.
    if value < 0:
        result = value
    else:
        result = -value if negative_hemisphere else value
    limit = 90 if axis == "lat" else 180
    return result if abs(result) <= limit else None


def parse_rx_line(line: str) -> dict | None:
    """Parse one RX line; ignore transmissions and retain location only as grid."""
    prefix, separator, payload = line.partition(" / ")
    if not separator:
        return None
    match = re.match(r"^(\S+)\s+.*\sRX$", prefix.strip())
    if not match:
        return None
    fields = [part.strip() for part in payload.split(" / ")]
    if len(fields) < 2:
        raise ValueError("RX line has no packet type and station")
    packet_type, station = fields[0].upper(), fields[1].upper()
    if not STATION.fullmatch(station):
        raise ValueError("RX line has an invalid station callsign")

    packet = {
        "ts": _timestamp(match.group(1)),
        "station": station,
        "packet_type": packet_type[:32],
        "path": ", ".join(part for part in fields[2:4] if part)[:160] or None,
        "rssi_dbm": None,
        "snr_db": None,
        "freq_offset_hz": None,
        "grid": None,
        "reported_distance_km": None,
    }

    # Find the metrics boundary by unit so extra digipeater hops do not shift GPS fields.
    rssi_index = next((i for i in range(2, len(fields))
                       if _measure(fields[i], "dBm") is not None), None)
    if rssi_index is not None:
        packet["path"] = ", ".join(part for part in fields[2:rssi_index] if part)[:160] or None

    if packet_type == "GPS" and rssi_index is not None and len(fields) > rssi_index + 5:
        packet["rssi_dbm"] = _measure(fields[rssi_index], "dBm")
        packet["snr_db"] = _measure(fields[rssi_index + 1], "dB")
        packet["freq_offset_hz"] = _measure(fields[rssi_index + 2], "Hz")
        lat = _coordinate(fields[rssi_index + 3], "lat")
        lon = _coordinate(fields[rssi_index + 4], "lon")
        if lat is not None and lon is not None:
            packet["grid"] = to_grid(lat, lon)
        packet["reported_distance_km"] = _measure(fields[rssi_index + 5], "km")
    return packet


class RFStore:
    """The RF dashboard's independent SQLite database."""

    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=2000")
        self.db.executescript(SCHEMA)

    def ingest_file(self, log_path: str, now=utc_now) -> int:
        """Ingest complete lines since the saved byte offset; handle truncate/rotation."""
        current_path = Path(log_path)
        stat = current_path.stat()
        state = self.db.execute("SELECT * FROM ingest_state WHERE id = 1").fetchone()
        same_file = (state["device"] == stat.st_dev and state["inode"] == stat.st_ino
                     and stat.st_size >= state["offset"])
        chunks = []
        if same_file:
            current_offset = state["offset"]
        else:
            current_offset = 0
            rotated = Path(log_path + ".1")
            try:
                rotated_stat = rotated.stat()
            except FileNotFoundError:
                rotated_stat = None
            if (rotated_stat and rotated_stat.st_dev == state["device"]
                    and rotated_stat.st_ino == state["inode"]
                    and rotated_stat.st_size >= state["offset"]):
                old_content, old_complete = self._read_complete(rotated, state["offset"])
                if old_complete:
                    chunks.extend(old_content[:old_complete].splitlines())

        content, complete = self._read_complete(current_path, current_offset)
        if complete:
            chunks.extend(content[:complete].splitlines())
        if not chunks and same_file:
            with self.db:
                self.db.execute("UPDATE ingest_state SET updated_ts = ?, last_error = NULL "
                                "WHERE id = 1", (now(),))
            return 0

        parsed, errors = [], 0
        for raw in chunks:
            try:
                record = parse_rx_line(raw.decode("utf-8", errors="replace"))
            except (ValueError, OverflowError):
                errors += 1
                continue
            if record is not None:
                parsed.append(record)

        with self.db:
            self.db.executemany(
                "INSERT INTO packets (ts, station, packet_type, path, rssi_dbm, snr_db, "
                "freq_offset_hz, grid, reported_distance_km) "
                "VALUES (:ts, :station, :packet_type, :path, :rssi_dbm, :snr_db, "
                ":freq_offset_hz, :grid, :reported_distance_km)", parsed)
            self.db.execute(
                "UPDATE ingest_state SET device = ?, inode = ?, offset = ?, parsed = parsed + ?, "
                "parse_errors = parse_errors + ?, updated_ts = ?, last_error = NULL WHERE id = 1",
                (stat.st_dev, stat.st_ino, current_offset + complete, len(parsed), errors, now()))
        return len(parsed)

    @staticmethod
    def _read_complete(path: Path, offset: int) -> tuple[bytes, int]:
        with path.open("rb") as source:
            source.seek(offset)
            content = source.read()
        return content, content.rfind(b"\n") + 1

    def prune(self, keep_days: int = KEEP_DAYS, now=None) -> int:
        """Delete packets older than keep_days; returns how many were deleted."""
        now = now or datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=keep_days)).astimezone(timezone.utc)
        with self.db:
            cur = self.db.execute("DELETE FROM packets WHERE ts < ?",
                                  (cutoff.isoformat(timespec="microseconds"),))
        return cur.rowcount

    def set_error(self, message: str, now=utc_now) -> None:
        with self.db:
            self.db.execute("UPDATE ingest_state SET last_error = ?, updated_ts = ? WHERE id = 1",
                            (message[:300], now()))

    def close(self) -> None:
        self.db.close()


def ingest_forever(db_path: str, log_path: str, interval: float = 5,
                   keep_days: int = KEEP_DAYS) -> None:
    """Background log collector. It never stops on an error: it reports each new error
    to stderr (never packet contents), records it for the page if it can, and tries
    again on the next scan. The page shows the last scan time, so a stuck collector
    is visible there."""
    store, last_error, last_prune = None, None, None
    while True:
        try:
            if store is None:
                store = RFStore(db_path)
            store.ingest_file(log_path)
            if last_prune is None or time.monotonic() - last_prune >= PRUNE_EVERY:
                store.prune(keep_days)
                last_prune = time.monotonic()
            if last_error:
                print(f"RF log ingestion recovered: {log_path}", file=sys.stderr, flush=True)
                last_error = None
        except Exception as exc:     # keep collecting whatever goes wrong
            message = f"{type(exc).__name__}: {exc}"
            if store is not None:
                try:
                    store.set_error(message)
                except sqlite3.Error:
                    pass
            if message != last_error:
                print(f"RF log ingestion failed for {log_path}: {message}",
                      file=sys.stderr, flush=True)
                last_error = message
        time.sleep(interval)
