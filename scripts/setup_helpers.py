"""Helper commands for setup.bat (kept out of the batch file for sanity)."""

from __future__ import annotations

import json
import pathlib
import secrets
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKEN_FILE = ROOT / "data" / "token.txt"


def _get(url: str, token: str, timeout: float = 5.0):
    request = urllib.request.Request(url, headers={"x-api-key": token, "authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def token() -> int:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not TOKEN_FILE.exists() or not TOKEN_FILE.read_text("utf-8").strip():
        TOKEN_FILE.write_text(secrets.token_urlsafe(18), "utf-8")
    print(TOKEN_FILE.read_text("utf-8").strip())
    return 0


def wait(base: str, token_value: str, timeout: float = 90.0) -> int:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            _get(f"{base}/health", token_value, timeout=3)
            return 0
        except Exception:
            time.sleep(1.0)
    return 1


def status(base: str, token_value: str) -> int:
    """Print 'ok', 'no-accounts', 'limited:<minutes>' or 'down'."""
    try:
        health = _get(f"{base}/health", token_value)
    except Exception:
        print("down")
        return 0
    accounts = health.get("accounts") or {}
    if not accounts.get("total"):
        print("no-accounts")
        return 0
    if accounts.get("usable"):
        print("ok")
        return 0
    print(f"limited:{int(float(accounts.get('next_reset_in') or 0) // 60)}")
    return 0


def models(base: str, token_value: str) -> int:
    try:
        payload = _get(f"{base}/v1/models", token_value)
    except Exception:
        print("   (no model list available)")
        return 0
    items = payload.get("data") or []
    default = 1
    for index, model in enumerate(items, start=1):
        label = model.get("display_name") or model.get("id") or "?"
        note = "" if model.get("available", True) else "  [locked]"
        print(f"   {index}. {label}{note}")
        if default == 1 and model.get("available", True):
            default = index
    print(f"DEFAULT={default}")
    return 0


def pick(base: str, token_value: str, choice: str) -> int:
    try:
        items = _get(f"{base}/v1/models", token_value).get("data") or []
    except Exception:
        items = []
    choice = (choice or "").strip()
    if choice.isdigit() and items:
        index = int(choice)
        if 1 <= index <= len(items):
            print(items[index - 1]["id"])
            return 0
    if choice:
        print(choice)  # a raw model id
        return 0
    if items:
        print(items[0]["id"])
        return 0
    print("claude-sonnet-4-5-20250929")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: setup_helpers.py token|wait|status|models|pick ...")
        return 2
    command, *rest = argv
    if command == "token":
        return token()
    if command == "wait":
        return wait(rest[0], rest[1])
    if command == "status":
        return status(rest[0], rest[1])
    if command == "models":
        return models(rest[0], rest[1])
    if command == "pick":
        return pick(rest[0], rest[1], rest[2] if len(rest) > 2 else "")
    print(f"unknown command {command}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
