"""A two-minute tour: normal traffic, a provider outage, recovery, and a spent budget.

Start the stack with `docker compose up --build -d --wait`, then run
`python3 scripts/demo.py`. It needs nothing but Python 3.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from typing import Any

GATEWAY = "http://localhost:8080"
SIMULATOR = "http://localhost:9100"
ADMIN = os.environ.get("GATEWAY_ADMIN_TOKEN", "local-admin")


def call(method: str, url: str, body: Any = None, token: str = ADMIN) -> tuple[int, Any]:
    headers = {"content-type": "application/json", "authorization": f"Bearer {token}"}
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def create_key(name: str, budget_usd: str) -> str:
    team = {
        "name": f"{name}-{int(time.time())}",
        "monthly_budget_usd": budget_usd,
        "requests_per_minute": 100_000,
        "tokens_per_minute": 100_000_000,
    }
    status, created = call("POST", f"{GATEWAY}/admin/v1/teams", team)
    if status != 201:
        raise SystemExit(f"Could not create a team: {created}")
    body = {"team_id": created["id"], "name": "demo"}
    return call("POST", f"{GATEWAY}/admin/v1/keys", body)[1]["key"]


def ask(key: str) -> tuple[int, str]:
    """Return the status, and the model that answered or the reason none did."""
    body = {"model": "smart", "messages": [{"role": "user", "content": "Hello!"}]}
    status, answer = call("POST", f"{GATEWAY}/v1/chat/completions", body, key)
    return status, answer["model"] if status == 200 else answer["error"]["code"]


def traffic(keys: list[str], seconds: float, workers: int = 8) -> None:
    """Send steady traffic and print who answered."""
    results: Counter[tuple[int, str]] = Counter()
    end = time.monotonic() + seconds

    def work(number: int) -> None:
        while time.monotonic() < end:
            results[ask(keys[number % len(keys)])] += 1
            time.sleep(0.1)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for (status, detail), count in results.most_common():
        print(f"   {count:5} x {status}  {detail}")
    failures = sum(count for (status, _), count in results.items() if status != 200)
    print(f"   failed: {failures}")


def main() -> None:
    call("DELETE", f"{SIMULATOR}/control")
    call("PUT", f"{SIMULATOR}/control/primary", {"first_token_delay_s": 0.08})
    call("PUT", f"{SIMULATOR}/control/backup", {"first_token_delay_s": 0.15})
    print("Watch it live: http://localhost:3000/d/gateway-providers\n")
    keys = [create_key("search", "50"), create_key("support", "2")]

    print("1. Everything works. The primary answers.")
    traffic(keys, 30)

    print("\n2. The primary goes down. Clients should not notice.")
    call("PUT", f"{SIMULATOR}/control/primary", {"mode": "server_error"})
    traffic(keys, 40)

    print("\n3. The primary recovers. Traffic returns by itself.")
    call("PUT", f"{SIMULATOR}/control/primary", {"first_token_delay_s": 0.08})
    traffic(keys, 40)

    print("\n4. A team with a tiny budget. It is stopped before it can overspend.")
    traffic([create_key("intern", "0.10")], 10)

    call("DELETE", f"{SIMULATOR}/control")


if __name__ == "__main__":
    main()
