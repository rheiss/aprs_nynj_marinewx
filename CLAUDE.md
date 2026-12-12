# CLAUDE.md

A small hobby project. It pulls NWS coastal marine forecasts for New York Harbor down to Cape May (zones ANZ338 and ANZ450–453) from NWS and relays them three ways: Discord posts (script or AWS Lambda), APRS bulletins over LoRa RF and APRS-IS, and an APRS message bot that answers questions. The repo and folder are named aprs_nynj_marinewx; the .py file names kept their original names (the Lambda handler depends on them). Plain Python 3, standard library only, no AI at runtime.

## Files

- `aprs_marinewx_discord.py`: the main script. It fetches, parses, builds Discord embeds and posts to the webhook in `DISCORD_WEBHOOK_URL`. Use `--dry-run` to print instead of posting, and `--periods N` to choose how many forecast periods are posted.
- `aprs_marinewx_discord_lambda.py`: the AWS Lambda handler. It imports `build_all_embeds` and `post_to_discord` from the main script and posts to `DISCORD_WEBHOOK_URL`; the event `{"dry_run": true}` returns the embeds instead. Deploy both .py files in one zip. Keep it a thin wrapper: parser and formatting changes belong in the main script.
- `aprs_marinewx_lora.py`: builds one APRS group bulletin per zone (at most 67 characters, ASCII) and sends it as AX.25 in KISS frames over TCP or serial. Hazards come from the api.weather.gov alerts service (official event names, real onset/end times, cancelled and expired alerts dropped), never from the forecast headline text, which was misread in bad weather. Wind and seas come from the forecast text via the parser in `aprs_marinewx_discord.py`, reporting the worst case for the period. When it can't read something it says `see NWS` instead of guessing; keep that rule. It only transmits with `--send` and a real `APRS_CALLSIGN`; keep both of those guardrails. The owner's iGate runs CA2RXU firmware: frames sent to its KISS TNC server (port 8001) go out on RF and, with "Enable APRS Bridge" on, up to APRS-IS too, so the script doesn't need its own APRS-IS connection. The firmware drops frames carrying its own callsign, so send under a different SSID (README has the full settings list).
- `test_aprs_marinewx_lora.py`: unittest tests for the bulletin text (`python3 -m unittest -v`, no network). When NWS wording turns up that's handled wrongly, add it as a test case first.
- `aprs_marinewx_bot.py`: APRS message bot. Logs into APRS-IS with filter `g/<call>`, acks every message, answers zone/HAZ/HELP commands using the bulletin code in `aprs_marinewx_lora.py`, and retries replies until acked. The `Bot` class has no networking (handle_line in, lines out) so it's tested without sockets. Keep the etiquette rules: ack every message, answer a retry only once, rate limit per station, rare "unknown command" replies (stops bot-to-bot loops), cache NWS data. It refuses to go live without a real callsign and passcode.
- `fake_aprsis.py`: pretend APRS-IS server on localhost for trying the bot by hand. `test_aprs_marinewx_bot.py` covers the bot's rules.
- `deploy/linode/`: how the owner runs it on a Linode: systemd units for the bot and for `cloudflared access tcp` (127.0.0.1:8001 on the server, carried through Cloudflare Access to the home iGate's KISS port), a crontab for the Discord post and bulletins, and a step-by-step README. Placeholders only; the real tunnel hostname, service token and passcode live on the server.
- `samples/`: real NWS zone files and an alerts response (`alerts.json`, its `updated` time is used as "now" in `--samples` mode) saved on 2026-12-12. They include a Small Craft Advisory and a Gale Watch headline that wraps onto two lines. Use them to test parser changes without the network.

## Working here

- Keep it simple: plain scripts, no frameworks, and no third-party packages unless the owner asks for one.
- Before posting anything for real, check with `python3 aprs_marinewx_discord.py --dry-run`.
- When changing the parser or the bulletin code, run `python3 -m unittest -v`.
- This repo is public. Never commit `.env`, webhook URLs, keys, or a real callsign or email. Configuration comes from environment variables (`DISCORD_WEBHOOK_URL`, `NWS_USER_AGENT`, `APRS_BOT_CALLSIGN`, `APRS_PASSCODE`); the APRS-IS passcode is personal and never goes in the repo; see `.env.example`.
- Ideas for later: post only when a forecast changes.
