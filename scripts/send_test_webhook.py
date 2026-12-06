#!/usr/bin/env python3
"""Send a correctly signed test webhook to the hub (stdlib only).

  python scripts/send_test_webhook.py lead
  python scripts/send_test_webhook.py lead --twice        # second call returns "duplicate"
  python scripts/send_test_webhook.py reply-optout
  python scripts/send_test_webhook.py lead --bad-sig      # expect HTTP 401
"""
import argparse
import hashlib
import hmac
import json
import os
import pathlib
import time
import urllib.error
import urllib.request

PRESETS = {
    "lead": ("lead", {"email": "founder@stripe.com", "name": "Alex Morgan", "company": "Acme Logistics",
                      "message": "We need a quote for an AI automation project. Looking to start this week, budget approved."}),
    "listing": ("listing", {"text": "Vintage Leather Messenger Bag\nGenuine full-grain leather, gently used, fits a 15 inch laptop, brass buckles.\nPrice: $89.50",
                            "hint": "second hand marketplace listing"}),
    "reply-interested": ("reply", {"from_email": "sam@acme-corp.io", "from_name": "Sam Lee", "subject": "Re: quick idea",
                                   "body": "Sounds good, can you send more details and pricing?"}),
    "reply-optout": ("reply", {"from_email": "jo@example.org", "from_name": "Jo", "subject": "Re: quick idea",
                               "body": "Please unsubscribe me, do not contact me again."}),
}


def load_env():
    env = dict(os.environ)
    path = pathlib.Path(__file__).resolve().parent.parent / ".env"
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip())
    return env


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("preset", choices=PRESETS)
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--twice", action="store_true")
    ap.add_argument("--bad-sig", action="store_true")
    a = ap.parse_args()
    env = load_env()
    secret = env.get("WEBHOOK_SECRET", "")
    if not secret:
        raise SystemExit("WEBHOOK_SECRET not found. Run: python scripts/gen_env.py")
    source, payload = PRESETS[a.preset]
    body = json.dumps(payload).encode()
    for i in range(2 if a.twice else 1):
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        if a.bad_sig:
            sig = "0" * 64
        req = urllib.request.Request(f"{a.url}/webhooks/{source}", data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Timestamp": ts, "X-Signature": f"sha256={sig}"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                print(f"#{i + 1} HTTP {r.status} {r.read().decode()}")
        except urllib.error.HTTPError as e:
            print(f"#{i + 1} HTTP {e.code} {e.read().decode()}")


if __name__ == "__main__":
    main()
