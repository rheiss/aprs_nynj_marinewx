# Running on a Linode (or any Linux server)

This runs everything except the iGate on a Linux server:

| What | How | Needs the tunnel? |
|------|-----|-------------------|
| APRS bot | systemd service, always on | no |
| Bot dashboard | systemd service on 127.0.0.1:8080, viewed through SSH | no |
| iGate RF dashboard | systemd service on 127.0.0.1:8081, reads `/var/log/lora-igate.log` | no |
| Discord post | cron, 6:15 AM and 4:30 PM | no |
| APRS bulletins (RF and APRS-IS) | cron, 6:20 AM and 4:20 PM | **yes**: the iGate is on your home network |

The bulletin script reaches the iGate through a Cloudflare Tunnel, so you don't need to open any port at home or on the server:

```
Linode                                     Cloudflare                     Home
aprs_marinewx_lora.py --kiss-tcp 127.0.0.1:8001
        │
cloudflared access tcp  ── Access (service token) ──►  tunnel ──►  cloudflared ──►  iGate :8001
(listens on 127.0.0.1:8001)                                        (Pi, NAS, ...)
```

The steps assume Ubuntu or Debian, a user named `marinewx`, and the project in `/home/marinewx/aprs_nynj_marinewx`. If you use other names, change the paths in the `.service` files and `crontab` to match.

## 1. At home: put the iGate behind the tunnel

Do this on the machine that already runs your `cloudflared` tunnel. The iGate can't run it.

1. **Give the iGate a fixed IP address** with a DHCP reservation in your router, e.g. `192.168.1.50`. The tunnel needs the IP address; the `.local` name may not work from it.
2. **Add a public hostname to the tunnel**, e.g. `kiss.yourdomain.com`, with service type **TCP** and URL `192.168.1.50:8001`.
   - In the Zero Trust dashboard, that's the tunnel's **Public Hostname** tab.
   - If your tunnel uses a `config.yml`, add an ingress rule above the catch-all rule:
     ```yaml
     ingress:
       - hostname: kiss.yourdomain.com
         service: tcp://192.168.1.50:8001
       - service: http_status:404
     ```
3. **Protect the hostname with Cloudflare Access. Don't skip this step.** The iGate's TNC port has no password, so without Access anyone who found the hostname could transmit under your callsign.
   - Create a service token under **Access → Service credentials → Service Tokens**, e.g. `linode-kiss`. Copy the Client ID and Client Secret; the secret is only shown once.
   - Add a **self-hosted** Access application for `kiss.yourdomain.com`. Give it one policy, with action **Service Auth**, that includes that service token.

## 2. On the Linode: one-time setup

```bash
# as root
adduser marinewx
apt update && apt install -y git python3
timedatectl set-timezone America/New_York
```

Install `cloudflared` from Cloudflare's package repository. The current commands are at https://pkg.cloudflare.com; on Debian and Ubuntu they are:

```bash
mkdir -p --mode=0755 /usr/share/keyrings
curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' \
  | tee /etc/apt/sources.list.d/cloudflared.list
apt update && apt install -y cloudflared
which cloudflared        # should be /usr/bin/cloudflared, as cloudflared-kiss.service expects
```

Get the code and set up `.env`, as the `marinewx` user:

```bash
su - marinewx
git clone https://github.com/rheiss/aprs_nynj_marinewx.git
cd aprs_nynj_marinewx
python3 -m unittest          # should end with OK
cp .env.example .env && nano .env && chmod 600 .env
mkdir -p ~/logs
```

In `.env`, fill in:

| Variable | Used by | Example |
|----------|---------|---------|
| `DISCORD_WEBHOOK_URL` | Discord post | your webhook |
| `DISCORD_WEBHOOK_URLS` | Discord post, optional | several webhooks in quotes, separated by spaces |
| `NWS_USER_AGENT` | everything | `nj-lora-aprs-marine-wx (YOURCALL, you@example.com)` |
| `APRS_BOT_CALLSIGN` | bot | `YOURCALL-12` |
| `APRS_PASSCODE` | bot | your APRS-IS passcode |
| `APRS_CALLSIGN` | bulletins | `YOURCALL-11` (not the iGate's own SSID) |

## 3. The tunnel client

```bash
# as root
mkdir -p /etc/cloudflared
cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/kiss.env.example /etc/cloudflared/kiss.env
nano /etc/cloudflared/kiss.env       # hostname and service token from step 1
chown root:root /etc/cloudflared/kiss.env && chmod 600 /etc/cloudflared/kiss.env

cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/cloudflared-kiss.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cloudflared-kiss
systemctl status cloudflared-kiss    # should be "active (running)"
```

Test it with a real send. This transmits on RF, so it needs your license:

```bash
su - marinewx -c 'cd aprs_nynj_marinewx && set -a && . ./.env && set +a && python3 aprs_marinewx_lora.py --send --kiss-tcp 127.0.0.1:8001'
```

Check that all five bulletins appear on aprs.fi. If the command fails with a connection error, run `journalctl -u cloudflared-kiss -n 50`. A `403` there means Access rejected the service token.

## 4. The bot

```bash
# as root
cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/marinewx-bot.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now marinewx-bot
journalctl -u marinewx-bot -f        # wait for "logresp YOURCALL-12 verified"
```

Then send `HELP` to `YOURCALL-12` from your phone's APRS app. Run the bot in only one place: two copies logged in with the same callsign keep pushing each other off APRS-IS.

## 4b. The dashboard

A web page showing what the bot has been doing, read from its history database. It listens on `127.0.0.1:8080` only, so it is not reachable from the internet and has no login.

```bash
# as root
cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/marinewx-dashboard.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now marinewx-dashboard
systemctl status marinewx-dashboard   # should be "active (running)"
```

To view it, on your own computer:

```bash
ssh -L 8080:localhost:8080 root@YOUR-LINODE
```

Leave that session open and go to http://localhost:8080.

For the map, put the bot's grid square in `.env`, e.g. `MARINEWX_BOT_GRID=FN20vr` for a server in Newark, then `systemctl restart marinewx-dashboard`. Without it the map still shows stations, just without the bot and distances. If port 8080 is taken (on the server or on your computer), set `MARINEWX_DASH_PORT` in `.env` and change both 8080s in the `ssh` command. Times are shown in New York time; set `MARINEWX_TZ` to change that.

## 4c. The iGate RF dashboard

The RF dashboard reads received-packet entries from `/var/log/lora-igate.log`, keeps its own history in `data/rf_stats.db`, and listens on `127.0.0.1:8081`. The service runs as `marinewx`, so the log must be readable by that account. The sample file mode `-rw-r--r--` allows this.

```bash
# as root
cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/marinewx-rf-dashboard.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now marinewx-rf-dashboard
systemctl status marinewx-rf-dashboard
```

View it from your computer:

```bash
ssh -L 8081:localhost:8081 root@YOUR-LINODE
```

Then open http://localhost:8081. The dashboard reads only `RX` records, discards exact coordinates after converting them to a six-character Maidenhead grid square, and does not store raw packet contents. Settings: `MARINEWX_RF_LOG` (default `/var/log/lora-igate.log`), `MARINEWX_RF_DB` (default `data/rf_stats.db`), `MARINEWX_RF_DASH_PORT` (default `8081`), and `MARINEWX_TZ`. Keep it local-only; it has no login. Check `journalctl -u marinewx-rf-dashboard -n 50` if the collector reports a log read error.

## 5. The schedule

```bash
su - marinewx
crontab ~/aprs_nynj_marinewx/deploy/linode/crontab     # replaces the user's crontab
crontab -l                                              # check
```

If the Discord post currently runs from AWS Lambda, turn off its EventBridge schedule, or each post will appear twice.

Logs are in `~/logs/discord.log` and `~/logs/bulletins.log`. Each Discord run adds about five timestamped lines; `grep "run finished" ~/logs/discord.log` shows every run's result. See "Logs" in the main README for the format and the `LOG_LEVEL` / `LOG_FORMAT` settings.

## Updating

```bash
su - marinewx -c 'cd aprs_nynj_marinewx && git pull && python3 -m unittest'
systemctl restart marinewx-bot marinewx-dashboard
```

If the RF dashboard is installed, also run `systemctl restart marinewx-rf-dashboard`. The cron jobs use the new code on their next run. If a `.service` file changed, copy it to `/etc/systemd/system/` again and run `systemctl daemon-reload` before restarting.

## If something stops working

| Symptom | Look at |
|---------|---------|
| No bot replies | `journalctl -u marinewx-bot -n 50` |
| Dashboard won't load | Is the `ssh -L` session still open? Then `journalctl -u marinewx-dashboard -n 50` |
| RF dashboard has no packets | Check `journalctl -u marinewx-rf-dashboard -n 50` and verify `marinewx` can read `/var/log/lora-igate.log` |
| Did a station get its reply? | `sqlite3 ~/aprs_nynj_marinewx/data/marinewx.db "SELECT ts, station, text, status FROM messages WHERE kind = 'reply' ORDER BY id DESC LIMIT 20"` (as marinewx; `apt install sqlite3` if it's missing) |
| Bulletins missing | `~/logs/bulletins.log`, then `journalctl -u cloudflared-kiss -n 50` |
| `Connection refused` to 127.0.0.1:8001 | `systemctl status cloudflared-kiss` |
| Tunnel up, but bulletins still fail | Is the home `cloudflared` running, is the iGate on Wi-Fi, and is its IP still the reserved one? |
| No Discord post | `~/logs/discord.log` |
