#!/usr/bin/env python3
"""
fake_aprsis.py - a pretend APRS-IS server on your own computer, for trying the bot
without touching the real APRS network. Nothing leaves your machine.

  Terminal 1:  python3 fake_aprsis.py
  Terminal 2:  APRS_BOT_CALLSIGN=YOURCALL-12 python3 aprs_marinewx_bot.py --server localhost:14580

Then type in terminal 1. Each line is sent to the bot as an APRS message:
  SANDY 2                  from the test station N0TEST-7
  W1ABC-9> HAZ             from another station
  !<raw packet line>       exactly as typed, e.g. a position or a bulletin:
                           !N0TEST-7>APRS,TCPIP*:!4044.16N/07410.32W-  (a position)
  quit                     stop

The bot's replies are printed, and acked the way a real radio would ack them.
Use --no-ack to see the bot retry. Any passcode is accepted.
"""

import argparse
import re
import socket
import threading
import time

TEST_STATION = "N0TEST-7"


class FakeAPRSIS:
    def __init__(self, port: int, auto_ack: bool):
        self.port, self.auto_ack = port, auto_ack
        self.client: socket.socket | None = None
        self.bot = None
        self.lock = threading.Lock()
        self.msgno = 0

    def serve(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", self.port))          # this computer only
        srv.listen(1)
        print(f"Fake APRS-IS listening on localhost:{self.port}. Waiting for the bot...")
        while True:
            conn, _ = srv.accept()
            with self.lock:
                self.client = conn
            self.write("# fake_aprsis 1.0")
            threading.Thread(target=self.read, args=(conn,), daemon=True).start()

    def read(self, conn: socket.socket) -> None:
        buf = b""
        while True:
            try:
                chunk = conn.recv(4096)
            except OSError:
                chunk = b""
            if not chunk:
                print("\n[bot disconnected]")
                with self.lock:
                    if self.client is conn:
                        self.client, self.bot = None, None
                return
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                self.got(raw.decode("utf-8", "replace").strip())

    def got(self, line: str) -> None:
        if not line:
            return
        if line.startswith("user "):
            self.bot = line.split()[1].upper()
            print(f"[bot logged in as {self.bot}: {line.split(' pass ')[0]} ...]")
            self.write(f"# logresp {self.bot} verified, server FAKE")
            print("Type a message for the bot (e.g. SANDY 2, HAZ, HELP):")
            return
        if line.startswith("#filter"):
            print(f"[bot filter now: {line[8:].strip()}]")
            return
        if line.startswith("#"):
            return
        print(f"  BOT> {line}")
        # Ack the bot's numbered replies, as the receiving radio would.
        m = re.match(r"^[^>]+>[^:]*::([^:]{9}):(.*)\{(\w{1,5})$", line)
        if m and self.auto_ack and not m.group(2).startswith(("ack", "rej")):
            to = m.group(1).strip()
            self.write(f"{to}>APRS,TCPIP*,qAC,FAKE::{self.bot.ljust(9)}:ack{m.group(3)}")
            print(f"  (auto-ack {m.group(3)} from {to})")

    def write(self, line: str) -> None:
        with self.lock:
            if self.client:
                self.client.sendall((line + "\r\n").encode())

    def keepalive(self) -> None:
        while True:
            time.sleep(20)
            self.write("# fake_aprsis keepalive")

    def type_loop(self) -> None:
        while True:
            try:
                text = input().strip()
            except EOFError:
                time.sleep(3600)                  # stdin closed: keep serving
                continue
            if text.lower() == "quit":
                return
            if not text:
                continue
            if not self.bot:
                print("[no bot connected yet]")
                continue
            if text.startswith("!"):
                self.write(text[1:])
                continue
            sender = TEST_STATION
            if m := re.match(r"^([A-Z0-9-]{3,9})>\s*(.+)$", text, re.I):
                sender, text = m.group(1).upper(), m.group(2)
            self.msgno += 1
            line = f"{sender}>APRS,TCPIP*,qAC,FAKE::{self.bot.ljust(9)}:{text}{{{self.msgno}"
            print(f"  YOU> {line}")
            self.write(line)


def main() -> None:
    ap = argparse.ArgumentParser(description="Pretend APRS-IS server for testing the bot locally.")
    ap.add_argument("--port", type=int, default=14580)
    ap.add_argument("--no-ack", action="store_true", help="don't ack the bot's replies")
    args = ap.parse_args()
    fake = FakeAPRSIS(args.port, auto_ack=not args.no_ack)
    threading.Thread(target=fake.serve, daemon=True).start()
    threading.Thread(target=fake.keepalive, daemon=True).start()
    fake.type_loop()


if __name__ == "__main__":
    main()
