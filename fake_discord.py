#!/usr/bin/env python3
"""
fake_discord.py - a pretend Discord webhook server on your own computer, for trying
the Discord post without touching a real channel. Nothing leaves your machine.

  Terminal 1:  python3 fake_discord.py
  Terminal 2:  DISCORD_WEBHOOK_URL=http://127.0.0.1:8765/api/webhooks/1/test \\
                 python3 aprs_marinewx_discord.py --samples samples

Every path is its own webhook, so several can be tried at once:
  DISCORD_WEBHOOK_URLS="http://127.0.0.1:8765/api/webhooks/1/test http://127.0.0.1:8765/api/webhooks/2/test"

Each message is printed roughly as Discord shows it. It also checks Discord's size
limits (2000-character content, 10 embeds, 6000 characters across embeds, ...) and
answers 400 like Discord does when one is broken.

Make a webhook misbehave (by its number in the URL):
  --fail 2         webhook 2 answers 404 Unknown Webhook, as if it was deleted
  --rate-limit 3   webhook 3 answers 429 Too Many Requests
  --save DIR       also save each message as a JSON file in DIR
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COLORS = {0xE53935: "🔴", 0xFB8C00: "🟠", 0x1E88E5: "🔵", 0x757575: "⚪"}
BOLD, PLAIN = ("\033[1m", "\033[0m") if sys.stdout.isatty() else ("", "")


def check_limits(payload: dict) -> list[str]:
    """Discord's documented webhook message limits. Returns what's broken, if anything."""
    problems = []
    if len(payload.get("content") or "") > 2000:
        problems.append("content over 2000 characters")
    if len(payload.get("username") or "") > 80:
        problems.append("username over 80 characters")
    embeds = payload.get("embeds") or []
    if len(embeds) > 10:
        problems.append(f"{len(embeds)} embeds (max 10)")
    total = 0
    for i, e in enumerate(embeds, start=1):
        title, desc = e.get("title") or "", e.get("description") or ""
        footer = (e.get("footer") or {}).get("text") or ""
        fields = e.get("fields") or []
        if len(title) > 256:
            problems.append(f"embed {i}: title over 256 characters")
        if len(desc) > 4096:
            problems.append(f"embed {i}: description over 4096 characters")
        if len(footer) > 2048:
            problems.append(f"embed {i}: footer over 2048 characters")
        if len(fields) > 25:
            problems.append(f"embed {i}: {len(fields)} fields (max 25)")
        total += len(title) + len(desc) + len(footer) + sum(
            len(f.get("name", "")) + len(f.get("value", "")) for f in fields)
    if total > 6000:
        problems.append(f"{total} characters across embeds (max 6000)")
    if not payload.get("content") and not embeds:
        problems.append("empty message")
    return problems


def render(webhook: str, payload: dict, problems: list[str]) -> str:
    """The message as text, close to how Discord lays it out."""
    def md(text: str) -> str:
        return re.sub(r"\*\*(.+?)\*\*", rf"{BOLD}\1{PLAIN}", text)

    embeds = payload.get("embeds") or []
    size = sum(len(e.get("title") or "") + len(e.get("description") or "") for e in embeds)
    out = [f"──── {datetime.now():%H:%M:%S}  webhook {webhook}  ·  {len(embeds)} embeds  ·  "
           f"{size:,} characters ────"]
    if payload.get("username"):
        out.append(f"{BOLD}{payload['username']}{PLAIN}")
    if payload.get("content"):
        out.append(md(payload["content"]))
    for e in embeds:
        dot = COLORS.get(e.get("color"), f"#{e.get('color', 0):06x}")
        out.append("")
        out.append(f"{dot} {BOLD}{e.get('title', '')}{PLAIN}  {e.get('url', '')}".rstrip())
        for line in (e.get("description") or "").split("\n"):
            out.append(f"   {md(line)}")
        if (e.get("footer") or {}).get("text"):
            out.append(f"   — {e['footer']['text']}")
    for p in problems:
        out.append(f"!! Discord would reject this: {p}")
    return "\n".join(out) + "\n"


class FakeDiscord:
    """The server. Usable from tests: start(port=0), then .url(n) and .received."""

    def __init__(self, fail=(), rate_limit=(), save: str | None = None, quiet=False):
        self.fail, self.rate_limit = {str(x) for x in fail}, {str(x) for x in rate_limit}
        self.save = Path(save) if save else None
        self.quiet = quiet
        self.received: list[tuple[str, dict]] = []   # (webhook number, payload)
        self.server: ThreadingHTTPServer | None = None

    def handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                m = re.match(r"^/api/webhooks/([^/]+)/[^/?]+", self.path)
                if not m:
                    return self.reply(404, {"message": "404: Not Found", "code": 0})
                hook = m.group(1)
                try:
                    payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                except ValueError:
                    return self.reply(400, {"message": "Cannot send an empty message", "code": 50006})
                if hook in fake.fail:
                    fake.say(f"──── webhook {hook}: answered 404 Unknown Webhook (--fail)\n")
                    return self.reply(404, {"message": "Unknown Webhook", "code": 10015})
                if hook in fake.rate_limit:
                    fake.say(f"──── webhook {hook}: answered 429 rate limited (--rate-limit)\n")
                    return self.reply(429, {"message": "You are being rate limited.",
                                            "retry_after": 2.5, "global": False})
                problems = check_limits(payload)
                fake.received.append((hook, payload))
                fake.say(render(hook, payload, problems))
                if fake.save:
                    fake.save.mkdir(parents=True, exist_ok=True)
                    name = f"{datetime.now():%Y%m%d-%H%M%S}-webhook{hook}.json"
                    (fake.save / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False))
                if problems:
                    return self.reply(400, {"message": "Invalid Form Body", "code": 50035,
                                            "errors": problems})
                self.send_response(204)
                self.end_headers()

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        return Handler

    def say(self, text: str) -> None:
        if not self.quiet:
            print(text, flush=True)

    def start(self, port: int = 8765) -> int:
        """Serve in a background thread on 127.0.0.1 only. Returns the port (useful with 0)."""
        self.server = ThreadingHTTPServer(("127.0.0.1", port), self.handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.server.server_address[1]

    def url(self, n) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/api/webhooks/{n}/test"

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Pretend Discord webhook server for local testing.")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--fail", action="append", default=[], metavar="N",
                    help="webhook N answers 404 Unknown Webhook (repeatable)")
    ap.add_argument("--rate-limit", action="append", default=[], metavar="N",
                    help="webhook N answers 429 Too Many Requests (repeatable)")
    ap.add_argument("--save", metavar="DIR", help="also save each message as JSON in DIR")
    args = ap.parse_args()

    fake = FakeDiscord(args.fail, args.rate_limit, args.save)
    port = fake.start(args.port)
    print(f"Fake Discord listening on 127.0.0.1:{port}. Point the script at:\n"
          f"  DISCORD_WEBHOOK_URL=http://127.0.0.1:{port}/api/webhooks/1/test\n"
          f"Ctrl-C to stop.\n", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        fake.stop()


if __name__ == "__main__":
    main()
