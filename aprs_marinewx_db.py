"""
aprs_marinewx_db.py - the bot's message history in SQLite (standard library only).

One row per APRS message the bot receives or sends. The bot writes it; a dashboard
can read it at the same time (WAL mode). Tables:

  messages
    id        row id
    ts        UTC time, ISO 8601 ("2026-12-12T21:43:08+00:00")
    dir       'rx' (to the bot) or 'tx' (from the bot)
    station   the other station's callsign
    text      the message text, without the {msgno
    msgno     the message number, if any
    kind      rx: request, duplicate (a retry we'd already answered), ack, rej
              tx: ack, reply
    result    rx requests: the zone (ANZ450...), help, haz, unknown, limited, ignored
    reply_to  tx replies: id of the request row they answer
    status    tx replies: pending, acked, rejected, expired (never acked)
    sends     tx replies: how many times it went out (1 to 3)
    done_at   tx replies: when it was acked, rejected or given up on

  events    what the bot itself did, for a health view
    id        row id
    ts        UTC time, as above
    kind      start      the bot started (detail: version and callsign)
              connected  TCP connection made (detail: HOST:PORT)
              login      APRS-IS accepted the login (detail: the server's name, e.g. T2FINLAND)
              disconnected  the connection dropped (detail: why)
              stopped    stopped with Ctrl-C (a systemd stop or restart shows only
                         as the next start)
              nws        fetched from NWS (detail: the zone, or alerts)
              nws_failed an NWS fetch failed (detail: what, and the error)
    detail    text, as above

Examples: replies that never reached the station, and restarts today
    SELECT ts, station, text FROM messages WHERE status = 'expired';
    SELECT ts, detail FROM events WHERE kind = 'start' AND ts >= date('now');
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id       INTEGER PRIMARY KEY,
    ts       TEXT NOT NULL,
    dir      TEXT NOT NULL CHECK (dir IN ('rx', 'tx')),
    station  TEXT NOT NULL,
    text     TEXT NOT NULL,
    msgno    TEXT,
    kind     TEXT NOT NULL,
    result   TEXT,
    reply_to INTEGER REFERENCES messages(id),
    status   TEXT,
    sends    INTEGER,
    done_at  TEXT
);
CREATE INDEX IF NOT EXISTS messages_ts ON messages (ts);
CREATE INDEX IF NOT EXISTS messages_station ON messages (station, ts);
CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY,
    ts     TEXT NOT NULL,
    kind   TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS events_kind ON events (kind, ts);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MessageStore:
    """Writes the bot's messages. Every method returns quickly and never raises:
    a database problem is reported to `warn` once and the bot keeps answering."""

    def __init__(self, path: str, now=utc_now, warn=print):
        self.now, self.warn = now, warn
        self.failed = False
        self.db = sqlite3.connect(path, isolation_level=None)   # autocommit
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=2000")
        self.db.executescript(SCHEMA)

    def _write(self, sql: str, args: tuple) -> int | None:
        try:
            rowid = self.db.execute(sql, args).lastrowid
            if self.failed:
                self.warn("Message history: writing again")
                self.failed = False
            return rowid
        except sqlite3.Error as e:
            if not self.failed:                       # once, not on every message
                self.warn(f"Message history: write failed ({e}); the bot carries on")
                self.failed = True
            return None

    def received(self, station: str, text: str, msgno: str | None, kind: str) -> int | None:
        return self._write("INSERT INTO messages (ts, dir, station, text, msgno, kind) "
                           "VALUES (?, 'rx', ?, ?, ?, ?)",
                           (self.now(), station, text, msgno, kind))

    def result(self, row: int | None, result: str) -> None:
        if row is not None:
            self._write("UPDATE messages SET result = ? WHERE id = ?", (result, row))

    def sent_ack(self, station: str, msgno: str) -> None:
        self._write("INSERT INTO messages (ts, dir, station, text, msgno, kind) "
                    "VALUES (?, 'tx', ?, ?, ?, 'ack')",
                    (self.now(), station, f"ack{msgno}", msgno))

    def sent_reply(self, station: str, text: str, msgno: str, reply_to: int | None) -> None:
        self._write("INSERT INTO messages (ts, dir, station, text, msgno, kind, reply_to, "
                    "status, sends) VALUES (?, 'tx', ?, ?, ?, 'reply', ?, 'pending', 1)",
                    (self.now(), station, text, msgno, reply_to))

    def resent(self, station: str, msgno: str) -> None:
        self._write("UPDATE messages SET sends = sends + 1 WHERE id = "
                    "(SELECT max(id) FROM messages WHERE kind = 'reply' AND station = ? "
                    "AND msgno = ? AND status = 'pending')", (station, msgno))

    def finished(self, station: str, msgno: str, status: str) -> None:
        """status: acked, rejected or expired."""
        self._write("UPDATE messages SET status = ?, done_at = ? WHERE id = "
                    "(SELECT max(id) FROM messages WHERE kind = 'reply' AND station = ? "
                    "AND msgno = ? AND status = 'pending')",
                    (status, self.now(), station, msgno))

    def event(self, kind: str, detail: str | None = None) -> None:
        self._write("INSERT INTO events (ts, kind, detail) VALUES (?, ?, ?)",
                    (self.now(), kind, detail))

    def close(self) -> None:
        self.db.close()
