# NJ Marine Forecast → Discord

Posts the National Weather Service coastal marine forecasts from New York Harbor down to Cape May, New Jersey, to a Discord channel. It's plain Python 3 with no third-party packages.

> **Unofficial.** This relays NWS forecasts as-is and may be late, incomplete or broken. Always check [weather.gov/marine](https://www.weather.gov/marine) before heading out.

| Zone   | Area                               | NWS office          |
|--------|------------------------------------|---------------------|
| ANZ338 | New York Harbor                    | New York (Upton)    |
| ANZ450 | Sandy Hook → Manasquan Inlet       | Mount Holly         |
| ANZ451 | Manasquan Inlet → Little Egg Inlet | Mount Holly         |
| ANZ452 | Little Egg Inlet → Great Egg Inlet | Mount Holly         |
| ANZ453 | Great Egg Inlet → Cape May         | Mount Holly         |

Each zone becomes a Discord embed with the NWS headlines (advisories, watches and warnings) and the next few forecast periods. Embeds are color-coded: red for a warning, orange for an advisory or watch, blue when nothing is in effect.

## Files

| File | What it does |
|------|--------------|
| `aprs_marinewx_discord.py` | Fetches the forecasts and posts them to Discord through a webhook. |
| `aprs_marinewx_discord_lambda.py` | AWS Lambda version. It fetches the forecasts and returns them as JSON, but doesn't post them. |
| `samples/` | Real NWS forecast files, saved for testing the parser without the network. |

## Setup

1. In Discord, go to **Server Settings → Integrations → Webhooks → New Webhook**, choose the channel, and copy the URL.
2. Set your environment variables:

   ```bash
   cp .env.example .env    # then edit .env
   set -a; source .env; set +a
   ```

   | Variable | Required | Notes |
   |----------|----------|-------|
   | `DISCORD_WEBHOOK_URL` | yes, unless you use `--dry-run` | **Keep it secret.** Anyone with this URL can post to your channel. |
   | `NWS_USER_AGENT` | recommended | NWS asks clients to identify themselves, e.g. `nj-lora-aprs-marine-wx (YOURCALL, you@example.com)` |

## Usage

```bash
python3 aprs_marinewx_discord.py --dry-run     # fetch and print the embeds; nothing is posted
python3 aprs_marinewx_discord.py               # fetch and post
python3 aprs_marinewx_discord.py --periods 3   # post 3 forecast periods per zone (default 2)
```

### Run it daily with cron

NWS issues the coastal waters forecast around 4 AM and 4 PM local time. This posts at 6:15 AM:

```cron
15 6 * * * cd /home/pi/marinewx && set -a && . ./.env && /usr/bin/python3 aprs_marinewx_discord.py >> marinewx.log 2>&1
```

### AWS Lambda

Upload `aprs_marinewx_discord_lambda.py` with handler `aprs_marinewx_discord_lambda.lambda_handler` on a Python 3.12 runtime, with a 30-second timeout. A test event such as `{"periods": 3}` is optional. To run it locally:

```bash
python3 aprs_marinewx_discord_lambda.py
```

## Data source

Forecasts come from the NWS zone text files at `tgftp.nws.noaa.gov/data/forecasts/marine/coastal/an/`. NWS data is public domain. The files in `samples/` were saved on 2026-12-12.

## Ideas / roadmap

- Post only when a forecast changes.
- Send a short summary over APRS / LoRa.
- Merge the two scripts so they share one parser.

## License

[MIT](LICENSE)
