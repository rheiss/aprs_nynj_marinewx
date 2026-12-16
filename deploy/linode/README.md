# Running on a Linode (or any Linux server)

This runs everything except the iGate on a Linux server:

| What | How | Needs the tunnel? |
|------|-----|-------------------|
| APRS bot | systemd service, always on | no |
| Bot dashboard | systemd service on 127.0.0.1:8080, viewed through SSH | no |
| iGate RF dashboard | systemd service on 127.0.0.1:8081, reads `/var/log/lora-igate.log` | no |
| iGate RF dashboard, satellite map | systemd service on 127.0.0.1:8082, reads the RF dashboard's database | no |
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

The iGate sends its log to the Linode over syslog, and the server's rsyslog writes those lines to `/var/log/lora-igate.log`. The RF dashboard reads that file, keeps received packets in its own database, `data/rf_stats.db`, for 365 days, and listens on `127.0.0.1:8081`.

### Getting the iGate's log onto the Linode

This is already running. These are the pieces to check, or to set up again on a new server:

- **On the iGate** (CA2RXU web page, Syslog section): turn syslog on, with the Linode's address as the server and port 514.
- **On the Linode**, rsyslog takes UDP 514 and writes the iGate's lines to their own file. For example, in `/etc/rsyslog.d/30-lora-igate.conf`:

  ```
  module(load="imudp")
  input(type="imudp" port="514")
  if $rawmsg contains "CA2RXU_LoRa_iGate" then {
      action(type="omfile" file="/var/log/lora-igate.log"
             template="RSYSLOG_FileFormat" fileCreateMode="0644")
      stop
  }
  ```

  Then run `systemctl restart rsyslog`. The dashboard needs `RSYSLOG_FileFormat`, because each line has to start with a full timestamp like `2026-12-13T15:58:52.227362-05:00`. It also needs `0644` (or the `marinewx` account in the file's group), because the service runs as `marinewx`.
- **Firewall:** syslog over UDP has no login and no encryption, so anyone who can reach port 514 can add lines to the log, and fake packets would show up on the dashboard. If you can, open 514 to your home address only, e.g. `ufw allow from YOUR-HOME-IP to any port 514 proto udp`. If your home address changes, update the rule.
- **Rotation:** without a rule the file grows forever. The dashboard follows a rotation as long as the previous file is left as `lora-igate.log.1`, uncompressed, so use `delaycompress`. In `/etc/logrotate.d/lora-igate`:

  ```
  /var/log/lora-igate.log {
      weekly
      rotate 4
      compress
      delaycompress
      missingok
      notifempty
      postrotate
          /usr/lib/rsyslog/rsyslog-rotate
      endscript
  }
  ```

To check that lines are arriving: `tail -f /var/log/lora-igate.log`, and look for `RX / ...` lines.

### The service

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

Then open http://localhost:8081. The dashboard reads only `RX` records, turns positions into six-character grid squares before saving them, and doesn't keep raw packet contents. Packets older than 365 days are deleted once an hour. The Collector status panel shows when the log was last read; if that goes stale, the page says so. Settings: `MARINEWX_RF_LOG` (default `/var/log/lora-igate.log`), `MARINEWX_RF_DB` (default `data/rf_stats.db`), `MARINEWX_RF_DASH_PORT` (default `8081`), and `MARINEWX_TZ`. It has no login, so keep it on localhost.

## 4d. The RF dashboard with a satellite map (optional)

The same RF page with Esri or USGS satellite imagery for the map. It reads the database the RF dashboard (4c) fills, so that one has to keep running.

```bash
# as root
cp /home/marinewx/aprs_nynj_marinewx/deploy/linode/marinewx-rf-satdashboard.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now marinewx-rf-satdashboard
```

View it with `ssh -L 8082:localhost:8082 root@YOUR-LINODE` and open http://localhost:8082. To put the iGate on the map, add its grid square to `.env`, e.g. `MARINEWX_RF_IGATE_GRID=FN20vr`, and restart the service. Your browser loads the map pictures from Esri and USGS, so the computer you view it on needs internet access; the server doesn't fetch anything.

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

If the RF dashboards are installed, also run `systemctl restart marinewx-rf-dashboard marinewx-rf-satdashboard`. The cron jobs use the new code on their next run. If a `.service` file changed, copy it to `/etc/systemd/system/` again and run `systemctl daemon-reload` before restarting.

## If something stops working

| Symptom | Look at |
|---------|---------|
| No bot replies | `journalctl -u marinewx-bot -n 50` |
| Dashboard won't load | Is the `ssh -L` session still open? Then `journalctl -u marinewx-dashboard -n 50` |
| RF dashboard has no packets | `tail /var/log/lora-igate.log`: are lines arriving? If not, check the iGate's syslog setting, `systemctl status rsyslog` and the firewall. If they are, check that `marinewx` can read the file, then `journalctl -u marinewx-rf-dashboard -n 50` |
| Did a station get its reply? | `sqlite3 ~/aprs_nynj_marinewx/data/marinewx.db "SELECT ts, station, text, status FROM messages WHERE kind = 'reply' ORDER BY id DESC LIMIT 20"` (as marinewx; `apt install sqlite3` if it's missing) |
| Bulletins missing | `~/logs/bulletins.log`, then `journalctl -u cloudflared-kiss -n 50` |
| `Connection refused` to 127.0.0.1:8001 | `systemctl status cloudflared-kiss` |
| Tunnel up, but bulletins still fail | Is the home `cloudflared` running, is the iGate on Wi-Fi, and is its IP still the reserved one? |
| No Discord post | `~/logs/discord.log` |
