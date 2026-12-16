# NY/NJ Marine Forecast: APRS and Discord

Relays the National Weather Service coastal marine forecasts from New York Harbor down to Cape May, New Jersey, in three ways:

- **Discord:** posts the forecast to a channel, from your computer or from AWS Lambda on a schedule.
- **APRS bulletins:** sends a short bulletin per zone over LoRa RF and to APRS-IS, through a KISS iGate.
- **APRS bot:** answers APRS messages: send it a zone name from any radio or app and it replies with that zone's forecast.

It's plain Python 3 with no third-party packages.

> **Unofficial.** This relays NWS forecasts as-is and may be late, incomplete or broken. Always check [weather.gov/marine](https://www.weather.gov/marine) before heading out.

| Zone   | Area                               | NWS office          |
|--------|------------------------------------|---------------------|
| ANZ338 | New York Harbor                    | New York (Upton)    |
| ANZ450 | Sandy Hook → Manasquan Inlet       | Mount Holly         |
| ANZ451 | Manasquan Inlet → Little Egg Inlet | Mount Holly         |
| ANZ452 | Little Egg Inlet → Great Egg Inlet | Mount Holly         |
| ANZ453 | Great Egg Inlet → Cape May         | Mount Holly         |

Each marine zone becomes a Discord embed with its watches, warnings and advisories, then the next few forecast periods. Embeds are color-coded: red for a warning, orange for an advisory or watch, blue when nothing is in effect. A last embed covers the beaches from Sandy Hook to Cape May: rip current, high surf, coastal flood, storm surge and tropical alerts for the four shore zones below. Other alerts for those zones, such as a Wind Advisory, aren't shown.

| Beach zone | Name | Covers |
|------------|------|--------|
| NJZ014 | Eastern Monmouth | Sandy Hook to Manasquan |
| NJZ026 | Coastal Ocean | Point Pleasant to Long Beach Island |
| NJZ025 | Coastal Atlantic | Brigantine, Atlantic City |
| NJZ024 | Atlantic Coastal Cape May | Ocean City to Cape May |

Hazards come from the NWS alerts service (`api.weather.gov`), not from the forecast text, so they carry exact start and end times and drop off when they end or are cancelled. If the alerts service can't be reached, the post shows the forecast's own headlines instead and says so.

## Files

| File | What it does |
|------|--------------|
| `aprs_marinewx_discord.py` | Fetches the forecasts and posts them to Discord through a webhook. |
| `aprs_marinewx_discord_lambda.py` | AWS Lambda version. It posts the same forecasts to Discord, reusing the code in `aprs_marinewx_discord.py`. |
| `aprs_marinewx_lora.py` | Sends a short APRS bulletin per zone over RF through a LoRa APRS device (or any TNC) that speaks KISS over TCP or USB serial. |
| `aprs_marinewx_bot.py` | APRS message bot: send it a zone name and it replies with the forecast. |
| `aprs_marinewx_dashboard.py` | Web page showing the bot's history: requests, delivery, stations and the bot's health. |
| `aprs_marinewx_rf_dashboard.py` | Local web dashboard for received RF packets and LoRa iGate signal statistics. |
| `aprs_marinewx_rf_satdashboard.py` | The same RF dashboard with a satellite map (Esri or USGS imagery, chosen on the page). Uses JavaScript; reads the RF database, doesn't collect. |
| `aprs_marinewx_rf_db.py` | Separate SQLite database and resumable syslog collector for the RF dashboard. |
| `aprs_marinewx_grid.py` | Maidenhead grid squares and distances, for the bot's position handling and the dashboard map. |
| `map_shapes.json` | Coastline and NWS marine zone outlines for the dashboard map (built by `tools/make_map_shapes.py`). |
| `aprs_marinewx_db.py` | The bot's message history in SQLite: every message in and out, and whether each reply was acked. |
| `fake_discord.py` | A pretend Discord webhook server on your own computer: shows each post as Discord would, checks Discord's size limits, and can fake failures. |
| `fake_aprsis.py` | A pretend APRS-IS server on your own computer, for testing the bot without the real network. |
| `test_aprs_marinewx_discord.py` | Tests for the Discord embeds, hazards and beach alerts. |
| `test_aprs_marinewx_bot.py` | Tests for the bot's message handling. |
| `test_aprs_marinewx_dashboard.py` | Tests for the dashboard's numbers and page. |
| `test_aprs_marinewx_rf_dashboard.py` | Tests for RF syslog parsing, storage and dashboard rendering. |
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
   | `DISCORD_WEBHOOK_URLS` | no | To post to several channels: their webhook URLs, separated by spaces, in quotes. Each gets the same message; if one fails, the rest still get it, and the log names the failed one by number (`webhook #2`), never by URL. |
   | `NWS_USER_AGENT` | recommended | NWS asks clients to identify themselves, e.g. `nj-lora-aprs-marine-wx (YOURCALL, you@example.com)` |

## Usage

```bash
python3 aprs_marinewx_discord.py --dry-run     # fetch and print the embeds; nothing is posted
python3 aprs_marinewx_discord.py               # fetch and post
python3 aprs_marinewx_discord.py --periods 3   # post 3 forecast periods per zone (default 2)
python3 aprs_marinewx_discord.py --dry-run --samples samples   # offline, from the saved files
```

### Logs

Each run writes a few log lines to stderr: when it started, what it built, the result for each webhook, and a summary with the exit code. Every line has a time, a level and `key=value` facts:

```text
2026-12-13 06:15:02 INFO  marinewx.discord run started mode=post webhooks=2 periods=2 source=nws
2026-12-13 06:15:03 INFO  marinewx.discord built zones_ok=5 zones_failed=0 alerts=ok marine_hazards=5 beach=none issued="403 AM EST Sun Dec 13 2026; 130 AM EST Sun Dec 13 2026"
2026-12-13 06:15:03 INFO  marinewx.discord posted webhook=1 seconds=0.31
2026-12-13 06:15:03 ERROR marinewx.discord post failed webhook=2 seconds=0.12 error="RuntimeError: Discord returned HTTP 404: ..."
2026-12-13 06:15:03 ERROR marinewx.discord run finished result=partial webhooks_ok=1 webhooks_failed=1 seconds=1.4 exit=1
```

- The last line's `result` is `ok` when everything worked, and `degraded` (a WARNING, exit code 0) when the post went out but a zone or the alerts were missing, after one retry each. `partial` or `all webhooks failed` (an ERROR, exit code 1) means a webhook didn't get the post.
- If a zone's forecast or the alerts don't arrive, the script waits 5 seconds and tries once more, logging `NWS fetch failed, retrying`. NWS's servers are sometimes slow for a moment, especially around issue times.
- `LOG_LEVEL=DEBUG` adds a line per zone: its issue time, number of periods and hazards. `WARNING` keeps only problems.
- `LOG_FORMAT=json` writes one JSON object per line instead, for log tools such as CloudWatch Logs Insights, Loki or `jq`.
- Webhook URLs never appear in the logs. Webhooks are named by number (`webhook=2`), and any URL that slips into a message is replaced with `<webhook>`.
- To find problems in a cron log: `grep -E "ERROR|WARNING" ~/logs/discord.log`. To see each run's result: `grep "run finished" ~/logs/discord.log`.

With `--dry-run`, the message JSON goes to stdout and the logs to stderr, so they don't mix.

### Try it without a real Discord channel

`fake_discord.py` pretends to be Discord, on your computer only. It prints each post roughly as Discord shows it, and checks Discord's size limits (10 embeds, 6000 characters across embeds, and so on), answering with an error as Discord would when one is broken.

```bash
python3 fake_discord.py                                   # terminal 1
DISCORD_WEBHOOK_URL=http://127.0.0.1:8765/api/webhooks/1/test \
  python3 aprs_marinewx_discord.py --samples samples      # terminal 2
```

Each webhook number in the URL is a separate webhook, so you can try several at once with `DISCORD_WEBHOOK_URLS`. To see how failures are handled, start it with `--fail 2` (webhook 2 acts deleted: 404 Unknown Webhook) or `--rate-limit 2` (429 Too Many Requests). `--save DIR` also saves each message as JSON.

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

### APRS bot

`aprs_marinewx_bot.py` answers APRS messages. Send a message to the bot's callsign from any APRS radio or app, and it replies:

| Message | Reply |
|---------|-------|
| `SANDY` (or `ANZ450`, `450`) | `SandyHk-Manasq GaleWtch fm Mon 1P. NW15-20G25 3-5ft` |
| `SANDY 3` | that, plus `Tngt SW5-10 2ft; Sun S5-15G20 2-3ft` |
| `HAZ` | `ANZ338 GaleWtch fm Mon 4P; ANZ450-453 GaleWtch fm Mon 1P` |
| `HELP` or `?` | the command list |

Zone names: `NYH` or `NYC` (ANZ338), `SANDY` (ANZ450), `MANASQ` or `LBI` (ANZ451), `AC` (ANZ452), `CAPEMAY` (ANZ453).

The bot connects to APRS-IS and receives only messages addressed to it, so it hears questions from anywhere: from radios through any iGate, and from apps. It acks every message and resends each reply until that's acked (3 tries at most). It answers a station at most 6 times in 5 minutes. Going over gets one notice (`Limit 6 requests per 5 min. Try again in 3 min`) and then silence until the window clears. It sends the "unknown command" reply at most once in 30 minutes per station (so two bots can't keep answering each other), and reuses NWS data for 15 minutes.

#### Message history

The bot keeps every message it receives and sends in a SQLite file, `data/marinewx.db` next to the script (the `data/` folder is gitignored). Set `MARINEWX_DB` in `.env` to keep it somewhere else, or to `off`. Each row is one message, with what was asked (the zone, `help`, `haz`, `unknown` or `limited`) and, for each reply, whether the station acked it or the bot gave up after 3 sends. The bot also asks APRS-IS for the position reports of stations that have messaged it (up to the 50 most recent users), and stores each one **only as its 6-character grid square** (about 4 × 5 km, e.g. `FM29sj`), in a `positions` table. Exact positions are never stored or logged. A station that never sends a position, such as a phone app in internet mode, simply has none. With `APRSFI_API_KEY` set in `.env` (a free key from your aprs.fi account settings), the bot looks such a station up on aprs.fi once (at most every 6 hours), after it has replied.

A second table, `events`, records what the bot itself does: each start, connect, login (with the APRS-IS server's name), disconnect and NWS fetch or failure. The columns of both are described at the top of `aprs_marinewx_db.py`. If the file can't be written, the bot says so once in its log and keeps answering.

```bash
sqlite3 data/marinewx.db "SELECT ts, station, text, result FROM messages WHERE kind = 'request' ORDER BY id DESC LIMIT 20"
sqlite3 data/marinewx.db "SELECT ts, station, text FROM messages WHERE status = 'expired'"   # never acked
sqlite3 data/marinewx.db "SELECT result, count(*) FROM messages WHERE kind = 'request' GROUP BY result"
sqlite3 data/marinewx.db "SELECT ts, kind, detail FROM events ORDER BY id DESC LIMIT 20"     # starts, logins, drops
```

#### Dashboard

`aprs_marinewx_dashboard.py` shows the history as a web page: requests and how many replies were delivered, a map of where requests come from (each station's grid square, the five marine zones in their real NWS shapes, orange where a hazard is in effect, and the bot), distance and direction from the bot to each station, what people asked for, requests by hour, recent conversations (filter by station, or show only replies that were never acked), stations, and the bot's health. Pick today, 7 days or 30 days; the page reloads every minute, or now with Reload now. The station filter matches the start of a callsign (`KD2` finds every KD2… station), or takes wildcards: `*` for any characters and `?` for one, so `*-9` finds every -9 SSID and `*ETU*` any callsign containing ETU.

```bash
python3 aprs_marinewx_dashboard.py              # http://127.0.0.1:8080
```

It opens the database read-only and listens on 127.0.0.1 only. It has no login, so don't put it on a public address. On a server, reach it with `ssh -L 8080:localhost:8080 yourserver`. Settings: `--db` or `MARINEWX_DB`, `--port` or `MARINEWX_DASH_PORT`, `MARINEWX_TZ` (default `America/New_York`), and `MARINEWX_BOT_GRID`, the bot's location as a grid square (e.g. `FN20vr` for Newark NJ), which puts the bot on the map and turns on distances. The map outlines come from `map_shapes.json` in the repo, so the dashboard fetches nothing for them; rebuild that file with `python3 tools/make_map_shapes.py` only if the zones change.

#### LoRa iGate RF dashboard

`aprs_marinewx_rf_dashboard.py` reads CA2RXU iGate syslog entries from `/var/log/lora-igate.log` and serves a separate dashboard on `127.0.0.1:8081`. The iGate sends its log to the server over syslog, and the server's rsyslog writes it to that file (setup in `deploy/linode/README.md`). The dashboard records only `RX` entries, in its own SQLite database, `data/rf_stats.db`, and keeps them for 365 days; TX and APRS-IS TX lines are ignored. It resumes from the saved file offset and handles truncation and the usual rename/create rotation when the rotated file is still available as `.1`. The page shows packet and station counts, RSSI/SNR/frequency offset, the reported range, a local SVG map, hourly activity, and recent receptions. It reads no outside map tiles and needs no JavaScript.

The collector stores approximate 6-character Maidenhead grid squares, not exact coordinates or raw packet text. The firmware writes western longitudes with a minus sign and an `E` (`-74.20000E`); the minus sign wins. The systemd unit runs as `marinewx`, so that account must be able to read the log.

```bash
python3 aprs_marinewx_rf_dashboard.py
```

Use `--log` or `MARINEWX_RF_LOG` to change the syslog file, `--db` or `MARINEWX_RF_DB` to change the separate database, and `--port` or `MARINEWX_RF_DASH_PORT` to change port 8081. `MARINEWX_TZ` also controls the displayed time zone. The dashboard has no login; keep it bound to localhost and use `ssh -L 8081:localhost:8081 yourserver` to view it remotely.

#### RF dashboard with a satellite map

`aprs_marinewx_rf_satdashboard.py` is the same page on `127.0.0.1:8082`, but its map shows satellite imagery, with a switch at the top right between **Esri World Imagery** (sharper) and **USGS The National Map** (public domain, US only), plus a "Place names" layer. Grid squares are drawn as boxes colored by packet count; hover over one to see its callsigns. The NWS marine zones are drawn as dashed outlines. The page remembers the chosen imagery and view across its one-minute reloads.

Unlike the other dashboards, this one uses JavaScript ([Leaflet](https://leafletjs.com) 1.9.4, served from `static/leaflet/`) and the visitor's browser loads the map pictures from Esri or USGS; no key or account is needed. Its Content-Security-Policy allows scripts from this server only and images from those two hosts only. The page itself still holds only grid squares.

It only reads `data/rf_stats.db`; the collector runs in `aprs_marinewx_rf_dashboard.py`, so keep that running too.

```bash
python3 aprs_marinewx_rf_satdashboard.py
```

Settings: `--db` or `MARINEWX_RF_DB`, `--port` or `MARINEWX_RF_SAT_PORT` (default 8082), `MARINEWX_TZ`, and `MARINEWX_RF_IGATE_GRID`, the iGate's grid square, which puts the iGate on the map. No login: keep it on localhost and use `ssh -L 8082:localhost:8082 yourserver`.

To see a reply without connecting to anything:

```bash
python3 aprs_marinewx_bot.py --ask "SANDY 3"                    # live NWS data
python3 aprs_marinewx_bot.py --ask HAZ --samples samples        # saved files, no network
```

#### 1. Test it on your own computer

`fake_aprsis.py` pretends to be an APRS-IS server, on your computer only. You type messages as if you were a station, and you see exactly what the bot would send. Nothing reaches the real APRS network, and no passcode is needed.

Terminal 1, the pretend server:

```bash
python3 fake_aprsis.py
```

Terminal 2, the bot:

```bash
APRS_BOT_CALLSIGN=YOURCALL-12 python3 aprs_marinewx_bot.py --server localhost:14580
```

Back in terminal 1, type messages. Every typed message comes from the same test station, so after 6 you'll get the limit notice. Use `CALL> text` to ask as a different station:

```text
SANDY 2                  a message from the test station N0TEST-7
W1ABC-9> HAZ             a message from another station
!<raw packet>            any raw APRS-IS line, e.g. a position the bot should ignore
quit                     stop
```

The pretend server acks the bot's replies the way a radio would. Start it with `--no-ack` to watch the bot resend replies (after 45 seconds, then 90 more).

#### 2. Go live

1. Pick a spare SSID for the bot, e.g. `YOURCALL-12`, different from your iGate and from the SSID you send bulletins with.
2. Put `APRS_BOT_CALLSIGN` and `APRS_PASSCODE` in `.env`. The passcode is the same one your iGate uses, because it depends only on your base callsign.
3. Run it:

   ```bash
   set -a; source .env; set +a
   python3 aprs_marinewx_bot.py          # connects to rotate.aprs2.net:14580
   ```

   The log should show `logresp YOURCALL-12 verified`. If it says `unverified`, the passcode is wrong, and the bot stops because it couldn't send replies.
4. From your phone's APRS app or a radio, send `HELP` to `YOURCALL-12`. The bot's log shows `RX` for the question and `TX` for the ack and the reply.

You're the control operator for the bot's automatic replies, under your callsign.

#### 3. Keep it running

The bot has to stay connected, so it needs an always-on machine, such as a Raspberry Pi (AWS Lambda won't work). It reconnects by itself if the connection drops. On a Pi, a systemd service restarts it after reboots and crashes. Save this as `/etc/systemd/system/marinewx-bot.service`, changing the paths and user:

```ini
[Unit]
Description=APRS marine forecast bot
After=network-online.target
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/aprs_nynj_marinewx
EnvironmentFile=/home/pi/aprs_nynj_marinewx/.env
ExecStart=/usr/bin/python3 aprs_marinewx_bot.py
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
```

Then run `sudo systemctl enable --now marinewx-bot`. Use `journalctl -u marinewx-bot -f` to watch its log.

To run the bot, the Discord post and the bulletins on a Linux server such as a Linode, see [deploy/linode/README.md](deploy/linode/README.md). It includes reaching the home iGate through a Cloudflare Tunnel.

### AWS Lambda

The Lambda posts the same message as the script. It imports `aprs_marinewx_discord.py`, so the zip must contain both files:

```bash
zip lambda.zip aprs_marinewx_discord.py aprs_marinewx_discord_lambda.py
```

1. Create a function on the **Python 3.12** runtime and upload `lambda.zip`. Set the handler to `aprs_marinewx_discord_lambda.lambda_handler`, and under **General configuration** set the timeout to **5 minutes**. A run normally takes a few seconds; the extra covers NWS being slow, with a retry for each zone, and Lambda only bills the time actually used. 128 MB of memory is plenty, and it needs no VPC or layers.
2. Under **Configuration → Environment variables**, add `DISCORD_WEBHOOK_URL` (or `DISCORD_WEBHOOK_URLS` for several channels, separated by spaces) and `NWS_USER_AGENT`. Anyone who can read the function's configuration can see the webhook, so limit who has access to it.
3. Test it with the event `{"dry_run": true}`. That returns the embeds without posting. Then run an empty event `{}` to post for real. `{"periods": 3}` changes how many forecast periods are posted.
4. Schedule it with an **EventBridge** trigger. For example, `cron(15 11,21 * * ? *)` posts at 6:15 AM and 4:15 PM EST. EventBridge cron runs in UTC, so in summer these times move an hour later in local time.

With several webhooks, the Lambda posts to all of them first, then errors if any failed. If a post fails, the run errors and the reason Discord gave (such as `Unknown Webhook` or a rate limit) is in CloudWatch Logs. To test locally:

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
