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
| `aprs_marinewx_discord_lambda.py` | AWS Lambda version. It posts the same forecasts to Discord, reusing the code in `aprs_marinewx_discord.py`. |
| `aprs_marinewx_lora.py` | Sends a short APRS bulletin per zone over RF through a LoRa APRS device (or any TNC) that speaks KISS over TCP or USB serial. |
| `test_aprs_marinewx_lora.py` | Tests for the RF bulletin text: real NWS wording, hazard times, length limits. Run `python3 -m unittest -v`. |
| `samples/` | Real NWS forecast files and an alerts response (`alerts.json`), saved for testing without the network. |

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

### APRS over LoRa (RF)

```bash
python3 aprs_marinewx_lora.py                     # preview the bulletins; nothing is transmitted
APRS_CALLSIGN=YOURCALL-10 python3 aprs_marinewx_lora.py --send --kiss-tcp 192.168.1.50:8001
APRS_CALLSIGN=YOURCALL-10 python3 aprs_marinewx_lora.py --send --kiss-serial /dev/ttyUSB0   # needs pyserial
```

The script sends one APRS group bulletin per zone, addressed `BLN1MWX` to `BLN5MWX`, each at most 67 characters, for example `SandyHk-Manasq SCA til 11A;GaleWtch fm Mon 1P. NW15-20G25 3-5ft`.

- **Hazards** (advisories, watches and warnings) come from the NWS alerts service at `api.weather.gov`, not from the forecast text. That gives the official hazard name and its real start and end times, and cancelled or expired alerts are left out. The most severe hazard comes first. If the alerts service can't be reached, a zone whose forecast has headlines says `Hazards:see NWS` instead.
- **Wind and seas** are the worst case for the first forecast period. For example, "NW winds 10 to 15 kt, increasing to 25 to 30 kt with gusts up to 40 kt" becomes `NW10-30G40`. If the wording can't be read, the bulletin says `see NWS` instead of guessing.
- **Too long for 67 characters?** Whole items are dropped (seas, then wind, then the least severe hazards, marked `more`) so a number is never cut in half.

Run the tests after any change to the bulletin code: `python3 -m unittest -v`. They need no network.

The script transmits only when you add `--send`, and it refuses to transmit under `N0CALL`. **You need an amateur radio license to transmit.** Keep bulletins infrequent: once or twice a day, after each NWS issuance, is plenty.

#### Sending through a CA2RXU LoRa APRS iGate (RF and APRS-IS)

The [CA2RXU LoRa APRS iGate](https://github.com/richonguzman/LoRa_APRS_iGate) firmware can take each frame from its TNC server, transmit it on RF and upload it to APRS-IS. The script needs no extra options for this:

```bash
APRS_CALLSIGN=YOURCALL-11 python3 aprs_marinewx_lora.py --send --kiss-tcp igate-YOURCALL-10.local:8001
```

The iGate announces itself on your local network as `igate-<its callsign>.local`, or you can use its IP address. Set these in the iGate's web page:

| Setting | Value | Why |
|---------|-------|-----|
| Enable TNC server (Port 8001) | on | The script connects to this port. |
| Protocol | KISS | The script sends KISS frames. In TNC2 (text) mode the iGate can't read them. |
| Enable LoRa Tx | on | Needed for **RF**. |
| Enable APRS Bridge | on | Needed for **APRS-IS**. It's off by default. |
| APRS-IS | enabled, with a valid passcode | The iGate uploads only while it's connected to APRS-IS. |
| Eco mode | off | The TNC server doesn't run in eco mode. |

**Use a different SSID from the iGate.** The firmware silently drops TNC frames that carry its own callsign, unless **Accept own frames** is on. If the iGate is `YOURCALL-10`, send as `YOURCALL-11` (or another SSID). If you send as `YOURCALL-10`, the only sign of the problem is "Ignored own frame" in the iGate's serial log.

To check a run, look for `<--- Got from TNC (KISS)` in the iGate's serial log, and search for your sending callsign on [aprs.fi](https://aprs.fi). Other iGates that hear your RF bulletins will upload them too. That's normal, because APRS-IS drops the duplicates.

### AWS Lambda

The Lambda posts the same message as the script. It imports `aprs_marinewx_discord.py`, so the zip must contain both files:

```bash
zip lambda.zip aprs_marinewx_discord.py aprs_marinewx_discord_lambda.py
```

1. Create a function on the **Python 3.12** runtime and upload `lambda.zip`. Set the handler to `aprs_marinewx_discord_lambda.lambda_handler`, and under **General configuration** set the timeout to **60 seconds**. 128 MB of memory is plenty, and it needs no VPC or layers.
2. Under **Configuration → Environment variables**, add `DISCORD_WEBHOOK_URL` and `NWS_USER_AGENT`. Anyone who can read the function's configuration can see the webhook, so limit who has access to it.
3. Test it with the event `{"dry_run": true}`. That returns the embeds without posting. Then run an empty event `{}` to post for real. `{"periods": 3}` changes how many forecast periods are posted.
4. Schedule it with an **EventBridge** trigger. For example, `cron(15 11,21 * * ? *)` posts at 6:15 AM and 4:15 PM EST. EventBridge cron runs in UTC, so in summer these times move an hour later in local time.

If a post fails, the run errors and the reason Discord gave (such as `Unknown Webhook` or a rate limit) is in CloudWatch Logs. To test locally:

```bash
python3 aprs_marinewx_discord_lambda.py          # dry run: prints the embeds
python3 aprs_marinewx_discord_lambda.py --post   # posts to DISCORD_WEBHOOK_URL
```

## Data source

Forecasts come from the NWS zone text files at `tgftp.nws.noaa.gov/data/forecasts/marine/coastal/an/`. NWS data is public domain. The files in `samples/` were saved on 2026-12-12.

## Ideas / roadmap

- Post only when a forecast changes.

## License

[MIT](LICENSE)
