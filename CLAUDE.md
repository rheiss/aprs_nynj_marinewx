# CLAUDE.md

A small hobby project. It pulls NWS coastal marine forecasts for New York Harbor down to Cape May (zones ANZ338 and ANZ450–453) from tgftp.nws.noaa.gov and posts them to a Discord channel. Plain Python 3, standard library only, no AI at runtime.

## Files

- `aprs_marinewx_discord.py`: the main script. It fetches, parses, builds Discord embeds and posts to the webhook in `DISCORD_WEBHOOK_URL`. Use `--dry-run` to print instead of posting, and `--periods N` to choose how many forecast periods are posted.
- `aprs_marinewx_discord_lambda.py`: the AWS Lambda handler. It imports `build_all_embeds` and `post_to_discord` from the main script and posts to `DISCORD_WEBHOOK_URL`; the event `{"dry_run": true}` returns the embeds instead. Deploy both .py files in one zip. Keep it a thin wrapper: parser and formatting changes belong in the main script.
- `aprs_marinewx_lora.py`: builds one APRS group bulletin per zone (at most 67 characters, ASCII) and sends it as AX.25 in KISS frames over TCP or serial. It imports the parser from `aprs_marinewx_discord.py`. It only transmits with `--send` and a real `APRS_CALLSIGN`; keep both of those guardrails. The owner's iGate runs CA2RXU firmware: frames sent to its KISS TNC server (port 8001) go out on RF and, with "Enable APRS Bridge" on, up to APRS-IS too, so the script doesn't need its own APRS-IS connection. The firmware drops frames carrying its own callsign, so send under a different SSID (README has the full settings list).
- `samples/`: real NWS zone files saved on 2026-12-12. They include a Small Craft Advisory and a Gale Watch headline that wraps onto two lines. Use them to test parser changes without the network.

## Working here

- Keep it simple: plain scripts, no frameworks, and no third-party packages unless the owner asks for one.
- Before posting anything for real, check with `python3 aprs_marinewx_discord.py --dry-run`.
- When changing the parser, check that it still reads every file in `samples/` correctly.
- This repo is public. Never commit `.env`, webhook URLs, keys, or a real callsign or email. Configuration comes from environment variables (`DISCORD_WEBHOOK_URL`, `NWS_USER_AGENT`); see `.env.example`.
- Ideas for later: post only when a forecast changes.
