"""Poll Roblox client/Studio versions and ping a Discord webhook on change.

No bot token, no gateway: a plain webhook + scheduler is enough.

Modes:
  python roblox_pinger.py              loop forever (default, 60s poll)
  python roblox_pinger.py --check-once one pass, then exit (GitHub Actions)
  python roblox_pinger.py --test-ping  send one test message, then exit

Setup:
  1. Discord: right-click your channel -> Edit Channel -> Integrations
     -> Webhooks -> New Webhook -> Copy Webhook URL.
  2. Your user ID: Discord Settings -> Advanced -> Developer Mode ON,
     right-click your name -> Copy User ID.
  3. Put both in .env (copied from .env.example) or real env vars.

First run only records the current versions (no ping). Later runs ping
only when a version actually changes (compared on clientVersionUpload).
"""

import argparse
import json
import logging
import os
import re
import time
from pathlib import Path

import requests

PLATFORMS = {
    "Windows Player": "https://clientsettingscdn.roblox.com/v2/client-version/windowsplayer",
    "Studio": "https://clientsettingscdn.roblox.com/v2/client-version/windowsstudio",
    "Mac Player": "https://clientsettingscdn.roblox.com/v2/client-version/macplayer",
}
STATE_FILE = Path(__file__).with_name("state.json")


def load_dotenv() -> None:
    """Tiny .env reader so local runs need no extra dependency. Real env wins."""
    env_file = Path(__file__).with_name(".env")
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv()
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()  # required, no default


def parse_user_ids(*raw_values: str) -> list[str]:
    """Comma/space/semicolon-separated user IDs, deduped, order kept."""
    ids: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        for part in re.split(r"[\s,;]+", (raw or "").strip()):
            if part.isdigit() and part not in seen:
                seen.add(part)
                ids.append(part)
    return ids


# You + every staff member to ping individually. Legacy PING_USER_ID merged in.
PING_USER_IDS = parse_user_ids(os.environ.get("PING_USER_IDS", ""), os.environ.get("PING_USER_ID", ""))


def mention_prefix() -> str:
    if PING_USER_IDS:
        return " ".join(f"<@{uid}>" for uid in PING_USER_IDS) + " "
    return "@here "


def allowed_mentions() -> dict:
    # Only ever ping exactly those users (or @here if none set) -- nothing else.
    if PING_USER_IDS:
        return {"users": list(PING_USER_IDS)}
    return {"parse": ["everyone"]}


def require_webhook() -> str:
    if not WEBHOOK_URL or "CHANGE_ME" in WEBHOOK_URL:
        raise SystemExit("DISCORD_WEBHOOK_URL is not set. See .env.example / README.md")
    return WEBHOOK_URL


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("roblox-pinger")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    # Retry: on Windows, OneDrive/antivirus can briefly lock state.json.
    for attempt in range(5):
        try:
            tmp.replace(STATE_FILE)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2 * (attempt + 1))


def fetch_version(url: str) -> tuple[str, str]:
    """Return (version, upload_hash). Raises on any bad response."""
    resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    version = data["version"]
    upload = data["clientVersionUpload"]
    if not version or not upload:
        raise ValueError(f"empty version payload: {data!r}")
    return version, upload


def send_ping(name: str, old_version: str, new_version: str, new_upload: str) -> None:
    payload = {
        "content": f"{mention_prefix()}Roblox update detected: **{name}**",
        "embeds": [
            {
                "title": f"Roblox update detected: {name}",
                "color": 15158332,  # red
                "fields": [
                    {"name": "Version", "value": f"`{old_version}` -> `{new_version}`", "inline": False},
                    {"name": "Build", "value": f"`{new_upload}`", "inline": False},
                ],
            }
        ],
        "allowed_mentions": allowed_mentions(),
    }
    resp = requests.post(require_webhook(), json=payload, timeout=10)
    resp.raise_for_status()


def send_test_ping() -> None:
    payload = {
        "content": f"{mention_prefix()}test ping from roblox-pinger. Update alerts work.",
        "allowed_mentions": allowed_mentions(),
    }
    resp = requests.post(require_webhook(), json=payload, timeout=10)
    resp.raise_for_status()
    log.info("test ping sent")


def check_platform(name: str, url: str, state: dict) -> None:
    version, upload = fetch_version(url)
    known = state.get(name)

    if known is None:
        state[name] = {"version": version, "upload": upload}
        log.info("%s baseline recorded: %s (%s)", name, version, upload)
        return

    if known["upload"] != upload:
        log.info("%s changed: %s -> %s", name, known["version"], version)
        send_ping(name, known["version"], version, upload)
        state[name] = {"version": version, "upload": upload}


def run_once() -> None:
    state = load_state()
    changed = False
    for name, url in PLATFORMS.items():
        try:
            before = json.dumps(state.get(name), sort_keys=True)
            check_platform(name, url, state)
            changed = changed or before != json.dumps(state.get(name), sort_keys=True)
        except (requests.RequestException, ValueError, KeyError) as exc:
            # Keep last-known state on any failure; retry next pass.
            log.warning("%s check failed (%s); keeping last-known version", name, exc)
    if changed:
        save_state(state)


def main() -> None:
    parser = argparse.ArgumentParser(description="Roblox version Discord pinger (webhook mode)")
    parser.add_argument("--check-once", action="store_true", help="one pass, then exit (GitHub Actions / cron)")
    parser.add_argument("--test-ping", action="store_true", help="send a test ping, then exit")
    args = parser.parse_args()

    require_webhook()
    if args.test_ping:
        send_test_ping()
        return
    if args.check_once:
        run_once()
        return

    log.info("starting, polling every %ss", POLL_SECONDS)
    while True:
        run_once()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
