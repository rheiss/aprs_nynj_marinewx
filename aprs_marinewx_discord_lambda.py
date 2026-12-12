"""
Lambda: fetch NWS marine forecasts (NY Harbor -> Cape May) and post them to a
Discord channel through a webhook. Fetching, parsing and posting all come from
aprs_marinewx_discord.py, so both files must be in the deployment zip.

Handler:  aprs_marinewx_discord_lambda.lambda_handler
Runtime:  Python 3.12   Timeout: 5 min (normally a few seconds; covers slow NWS and retries)   Memory: 128 MB   No VPC, no layers.
Env:
  DISCORD_WEBHOOK_URL  required to post (a secret: anyone with it can post to the channel)
  DISCORD_WEBHOOK_URLS optional, several webhooks separated by spaces: posts to each
  NWS_USER_AGENT       recommended, e.g. "nj-lora-aprs-marine-wx (YOURCALL, you@example.com)"
Event (all optional):
  {"periods": 3}       forecast periods per zone (default 2)
  {"dry_run": true}    build the embeds and return them without posting
"""

import logging
import os

from aprs_marinewx_discord import ZONES, build_all_embeds, post_to_all, setup_logging, webhook_urls

# Lambda sends stderr to CloudWatch Logs. LOG_LEVEL and LOG_FORMAT work here too;
# LOG_FORMAT=json makes the lines searchable with CloudWatch Logs Insights.
setup_logging()
log = logging.getLogger("marinewx.lambda")


def lambda_handler(event, context):
    event = event or {}
    n_periods = int(event.get("periods", 2))
    dry_run = bool(event.get("dry_run", False))

    webhooks = webhook_urls()
    if not webhooks and not dry_run:
        raise RuntimeError("DISCORD_WEBHOOK_URL(S) is not set (or send {\"dry_run\": true})")

    embeds, failures, alerts_ok = build_all_embeds(n_periods)   # errors go to CloudWatch Logs
    ok = len(ZONES) - failures
    if ok == 0:
        raise RuntimeError("All zones failed; nothing posted")

    if dry_run:
        return {"posted": False, "ok": ok, "failed": failures, "embeds": embeds}

    failed = post_to_all(webhooks, embeds)           # logs each webhook's result
    posted = len(webhooks) - len(failed)
    degraded = failures > 0 or not alerts_ok
    log.log(logging.WARNING if (failed or degraded) else logging.INFO, "run finished",
            extra={"fields": {"result": "partial" if failed else "degraded" if degraded else "ok",
                              "zones_ok": ok, "alerts": "ok" if alerts_ok else "failed",
                              "webhooks_ok": posted, "webhooks_failed": len(failed)}})
    if failed:   # after trying them all, so one bad webhook doesn't block the others
        raise RuntimeError(f"Posted to {posted} of {len(webhooks)} webhooks; " + "; ".join(failed))
    return {"posted": True, "ok": ok, "failed": failures, "webhooks": posted}


if __name__ == "__main__":
    # Local test: python3 aprs_marinewx_discord_lambda.py           (dry run)
    #             python3 aprs_marinewx_discord_lambda.py --post    (posts to DISCORD_WEBHOOK_URL)
    import json
    import sys

    result = lambda_handler({"dry_run": "--post" not in sys.argv}, None)
    print(json.dumps(result, indent=2, ensure_ascii=False))
