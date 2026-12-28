"""Bounded, read-only check of the default provider before starting a batch."""
from __future__ import annotations

import os
import time

import requests


class DeepSeekError(RuntimeError):
    pass


class InsufficientBalance(DeepSeekError):
    def __init__(self) -> None:
        super().__init__("DeepSeek API error 402: Insufficient Balance")


def ensure_ready() -> None:
    key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise DeepSeekError("Missing provider credential")
    # Never forward credentials for an alternate endpoint to the default service.
    if os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") not in (
        "https://api.deepseek.com", "https://api.deepseek.com/v1"
    ):
        raise DeepSeekError("Account check requires the default provider")
    for attempt in range(3):
        try:
            with requests.get(
                "https://api.deepseek.com/user/balance",
                headers={"Authorization": "Bearer " + key},
                timeout=(5, 12),
                allow_redirects=False,
            ) as response:
                code = response.status_code
                if code == 402:
                    raise InsufficientBalance()
                if code == 200:
                    account = response.json()
                    available = account.get("is_available") if isinstance(account, dict) else None
                    if available is False:
                        raise InsufficientBalance()
                    if available is True:
                        return
                elif code not in (408, 429) and code < 500:
                    raise DeepSeekError(f"Account check rejected (HTTP {code})")
        except (requests.RequestException, ValueError):
            pass
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise DeepSeekError("Provider availability could not be confirmed")


if __name__ == "__main__":
    try:
        ensure_ready()
    except DeepSeekError as error:
        raise SystemExit(str(error)) from None
    print("Account check passed.")
