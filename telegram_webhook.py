import time
import requests
from config import BOT_TOKEN


# cloudflared exposes the current quick-tunnel hostname on its metrics server.
# Keep the port in sync with --metrics in ecosystem.config.js.
QUICKTUNNEL_URL = "http://127.0.0.1:20245/quicktunnel"

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

POLL_INTERVAL = 5          # seconds between tunnel-hostname checks
SET_WEBHOOK_ATTEMPTS = 6   # bounded retries; Telegram DNS for trycloudflare can be flaky
SET_WEBHOOK_BACKOFF = 5    # seconds between setWebhook retries


def get_tunnel_hostname():
    """Return cloudflared's current quick-tunnel hostname, or None if not ready."""
    try:
        resp = requests.get(QUICKTUNNEL_URL, timeout=5)
        if resp.ok:
            return resp.json().get("hostname")
    except Exception as e:
        print("Tunnel metrics not ready:", e)
    return None


def wait_until_reachable(base_url, attempts=6):
    """Wait until the tunnel actually answers, so Telegram can resolve it.

    Any HTTP status (even 502) means DNS resolved and Cloudflare is routing,
    which is enough for Telegram's setWebhook resolution to succeed.
    """
    for _ in range(attempts):
        try:
            resp = requests.get(base_url, timeout=10)
            print(f"Tunnel reachable (status {resp.status_code})")
            return True
        except Exception as e:
            print("Tunnel not reachable yet:", e)
            time.sleep(3)
    return False


def set_webhook(webhook_url):
    """Try to register the webhook; return True once Telegram accepts it."""
    for attempt in range(SET_WEBHOOK_ATTEMPTS):
        try:
            resp = requests.get(
                f"{API}/setWebhook",
                params={"url": webhook_url},
                timeout=10,
            )
            print(resp.text)
            if resp.ok and resp.json().get("ok"):
                return True
        except Exception as e:
            print("setWebhook failed:", e)

        print(f"Retrying setWebhook ({attempt + 1}/{SET_WEBHOOK_ATTEMPTS})...")
        time.sleep(SET_WEBHOOK_BACKOFF)
    return False


def point_webhook_at(hostname):
    """Delete the old webhook and set a new one for the given tunnel hostname."""
    base_url = f"https://{hostname}"
    wait_until_reachable(base_url)

    try:
        requests.get(f"{API}/deleteWebhook", timeout=10)
        print("Old webhook deleted")
    except Exception as e:
        print("deleteWebhook failed (continuing):", e)

    webhook_url = f"{base_url}/webhook"
    if set_webhook(webhook_url):
        print("Webhook updated:", webhook_url)
        return True
    print("Could not set webhook for", webhook_url, "- will retry on next cycle")
    return False


def main():
    print("Webhook watcher started; polling", QUICKTUNNEL_URL)
    active_hostname = None

    while True:
        hostname = get_tunnel_hostname()

        if not hostname:
            print("Waiting for Cloudflare URL...")
        elif hostname != active_hostname:
            print("Tunnel hostname changed:", active_hostname, "->", hostname)
            if point_webhook_at(hostname):
                active_hostname = hostname

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
