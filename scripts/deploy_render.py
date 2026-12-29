#!/usr/bin/env python3
"""One-command Render deploy (run AFTER the GitHub repo exists
and code is pushed; GitHub App here cannot create repositories).

  python3 scripts/deploy_render.py --repo https://github.com/<owner>/qr-print

Creates NEW free web service qr-print-cloud (never touches
livocal-relay), sets env: CLOUD_ADMIN_TOKEN (generated),
CLOUD_SHOP_ID + CLOUD_SHOP_TOKEN_HASH (generated pairing token,
hash only on Render), OPENAI_API_KEY placeholder (owner pastes
real key in DESKTOP settings; cloud holds no AI key by design).
Pairing token + admin token are written ONLY to
~/.photo-print-cloud-secrets.json (0600) and printed once for the
owner to paste into desktop Settings. Never commit that file.
Render credential comes from the custom.render connector helper.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response

BASE = "https://api.render.com"
OWNER_ID = "tea-d10v3mq4d50c73b72f60"  # Shojib's workspace (verified)
SERVICE_NAME = "qr-print-cloud"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def call(method, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    add_surrogate_to_request(req, "custom.render",
                             allowed_hosts=["api.render.com"])
    try:
        with urllib.request.build_opener(NoRedirect()).open(
                req, timeout=60) as resp:
            return read_json_response(resp)
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code} {method} {path}: "
              f"{exc.read().decode(errors='replace')}", file=sys.stderr)
        raise


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True,
                    help="https://github.com/<owner>/qr-print")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--shop-name", default="")
    args = ap.parse_args()

    services = call("GET", "/v1/services?limit=50")
    for entry in services:
        svc = entry.get("service", entry)
        if svc.get("name") == SERVICE_NAME:
            print(f"Already exists: {svc['id']} "
                  f"{(svc.get('serviceDetails') or {}).get('url')}")
            return

    admin_token = secrets.token_urlsafe(32)
    shop_id = "shop-" + secrets.token_hex(4)
    pairing_token = secrets.token_urlsafe(32)
    body = {
        "type": "web_service",
        "name": SERVICE_NAME,
        "ownerId": OWNER_ID,
        "repo": args.repo,
        "branch": args.branch,
        "autoDeployTrigger": "commit",
        "envVars": [
            {"key": "CLOUD_ADMIN_TOKEN", "value": admin_token},
            {"key": "CLOUD_SHOP_ID", "value": shop_id},
            {"key": "CLOUD_SHOP_TOKEN_HASH",
             "value": hashlib.sha256(pairing_token.encode()).hexdigest()},
            {"key": "CLOUD_SHOP_NAME", "value": args.shop_name},
            {"key": "OPENAI_API_KEY",
             "value": "PASTE_IN_DESKTOP_SETTINGS_NOT_HERE"},
            {"key": "PHOTO_PRINT_SHOP_PIN",
             "value": "SET_IN_DESKTOP_SETTINGS"},
        ],
        "serviceDetails": {
            "env": "python", "plan": "free", "region": "singapore",
            "healthCheckPath": "/health",
            "envSpecificDetails": {
                "buildCommand": "pip install -r requirements-cloud.txt",
                "startCommand": "python3 cloud_relay.py",
            },
        },
    }
    created = call("POST", "/v1/services", body)
    svc = created.get("service", created)
    url = (svc.get("serviceDetails") or {}).get("url")
    secrets_file = Path.home() / ".photo-print-cloud-secrets.json"
    secrets_file.write_text(json.dumps({
        "service_id": svc.get("id"), "url": url, "shop_id": shop_id,
        "pairing_token": pairing_token, "admin_token": admin_token,
        "customer_url": f"{url}/s/{shop_id}/",
    }, indent=2), encoding="utf-8")
    secrets_file.chmod(0o600)
    print(f"Service: {svc.get('id')}  URL: {url}")
    print(f"Customer QR URL: {url}/s/{shop_id}/")
    print(f"Shop ID: {shop_id}")
    print(f"Pairing token (paste in desktop Settings): {pairing_token}")
    print(f"Saved also to {secrets_file} (0600, never commit)")

    for _ in range(60):  # wait for first deploy health
        try:
            with urllib.request.urlopen(url + "/health",
                                        timeout=10) as resp:
                if resp.status == 200:
                    print("Health OK:", resp.read().decode())
                    return
        except Exception:
            pass
        time.sleep(10)
    print("Deploy still building; check Render dashboard.")


if __name__ == "__main__":
    main()
