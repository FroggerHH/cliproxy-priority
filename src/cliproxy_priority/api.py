"""CLIProxyAPI v8 management API. No OAuth secrets or response bodies in logs."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

import httpx

from .policy import Quota, Window

BASE = "http://127.0.0.1:8317/v8/management/"
USAGE = "https://chatgpt.com/backend-api/wham/usage"


class Failure(Exception):
    """Only non-sensitive, locally constructed diagnostics."""


class ForbiddenProbe(Failure):
    """Suspend upstream probes until an explicit operator reset."""


def parse_signals(raw: dict[str, Any]) -> Quota | None:
    try:
        seen = int(datetime.fromisoformat(raw["observed_at"]).timestamp())
        values = {k.lower(): v for k, v in raw["signals"].items()}

        def window(which: str, duration: int) -> Window:
            key = f"x-codex-{which}-"
            if int(values[key + "window-minutes"]) != duration:
                raise ValueError
            reset = values.get(key + "reset-at")
            return Window(
                int(reset) if reset else seen + int(values[key + "reset-after-seconds"]),
                float(values[key + "used-percent"]),
            )

        return Quota(
            seen,
            window("primary", 300),
            window("secondary", 10080),
            values.get("x-codex-limit-reached") == "true"
            or values.get("x-codex-allowed") == "false",
        )
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def parse_usage(body: str, now: int) -> Quota:
    rate = json.loads(body)["rate_limit"]

    def window(name: str, seconds: int) -> Window:
        raw = rate[name + "_window"]
        if raw["limit_window_seconds"] != seconds:
            raise Failure("unexpected quota duration")
        return Window(int(raw["reset_at"]), float(raw["used_percent"]))

    return Quota(
        now,
        window("primary", 18000),
        window("secondary", 604800),
        rate.get("limit_reached") is True or rate.get("allowed") is False,
    )


@dataclass(frozen=True, repr=False)
class Account:
    name: str
    index: str
    account_id: str
    priority: int | None
    enabled: bool
    unavailable: bool
    quota: Quota | None

    @property
    def key(self) -> str:
        return sha256((self.index + "\0" + self.account_id).encode()).hexdigest()


class Management:
    def __init__(self, client: httpx.Client):
        self.client = client

    def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self.client.request(method, path, **kwargs)
        if response.status_code != 200:
            raise Failure(f"{method} {path}: HTTP {response.status_code}")
        result = response.json()
        if not isinstance(result, dict):
            raise Failure("unexpected management response")
        return result

    def accounts(self) -> dict[str, Account]:
        data = self.request("GET", "credentials")
        rows = data["files"]
        if (
            not isinstance(rows, list)
            or data.get("has_more")
            or data.get("total", len(rows)) != len(rows)
        ):
            raise Failure("incomplete credentials response")
        accounts: dict[str, Account] = {}
        for row in rows:
            if (
                row["provider"] != "codex"
                or row["runtime_only"]
                or row.get("source", "file") != "file"
                or not row["name"].endswith(".json")
            ):
                continue
            account_id = (row.get("id_token") or {}).get("chatgpt_account_id", "")
            if not account_id or not row["auth_index"]:
                continue
            if "priority" in row and type(row["priority"]) is not int:
                continue
            if type(row["disabled"]) is not bool or type(row["unavailable"]) is not bool:
                raise Failure("invalid account state")
            a = Account(
                row["name"],
                row["auth_index"],
                account_id,
                row.get("priority"),
                not row["disabled"],
                row["unavailable"],
                parse_signals(row.get("quota", {})),
            )
            if a.key in accounts or any(x.name == a.name for x in accounts.values()):
                raise Failure("ambiguous credential")
            accounts[a.key] = a
        return accounts

    def probe(self, account: Account, now: int) -> Quota:
        data = self.request(
            "POST",
            "requests/api-call",
            json={
                "auth_index": account.index,
                "method": "GET",
                "url": USAGE,
                "header": {
                    "Authorization": "Bearer $TOKEN$",
                    "ChatGPT-Account-Id": account.account_id,
                    "Accept": "application/json",
                },
            },
        )
        if data["status_code"] == 403:
            raise ForbiddenProbe("usage HTTP 403")
        if data["status_code"] != 200:
            raise Failure(f"usage HTTP {int(data['status_code'])}")
        return parse_usage(data["body"], now)

    def set_priority(self, account: Account, target: int | None) -> None:
        result = self.request(
            "PATCH", "credentials/fields", json={"name": account.name, "priority": target}
        )
        if result.get("status") != "ok":
            raise Failure("unexpected PATCH response")
