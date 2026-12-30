"""Every metric the gateway exposes.

Labels hold only values from a small, known set. Request, key and user IDs belong in
traces: as labels, each one would create a new time series.
"""

from prometheus_client import Counter, Gauge, Histogram

_FAST = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1, 2.5)
_MODEL = (0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)

REQUESTS = Counter(
    "gateway_requests", "Chat requests by final outcome", ["route", "team", "outcome"]
)
ATTEMPTS = Counter("gateway_attempts", "Calls to providers", ["provider", "model", "result"])
FAILOVERS = Counter(
    "gateway_failovers", "Moves to another target", ["route", "source", "target", "reason"]
)
OVERHEAD = Histogram(
    "gateway_overhead_seconds", "Time added before calling a provider", ["phase"], buckets=_FAST
)
FIRST_TOKEN = Histogram(
    "gateway_time_to_first_token_seconds",
    "Time from calling a provider to its first content",
    ["provider", "model"],
    buckets=_MODEL,
)
DURATION = Histogram("gateway_request_duration_seconds", "Whole request", ["route"], buckets=_MODEL)
IN_FLIGHT = Gauge("gateway_requests_in_flight", "Chat requests being served")
TOKENS = Counter("gateway_tokens", "Tokens used", ["team", "model", "kind"])
COST = Counter("gateway_cost_usd", "Money spent, in US dollars", ["team", "model"])
BUDGET_USED = Gauge("gateway_budget_used_ratio", "Share of the monthly budget spent", ["team"])
BREAKER = Gauge("gateway_breaker_state", "0 closed, 1 half open, 2 open", ["provider", "model"])
REJECTIONS = Counter("gateway_limit_rejections", "Requests refused by a limit", ["team", "limit"])
STORE_UP = Gauge("gateway_store_up", "1 if Redis is usable, 0 while running without it")
LEDGER_LAG = Gauge("gateway_ledger_lag_seconds", "Age of the oldest unsaved usage event")
LEDGER_DRIFT = Gauge(
    "gateway_ledger_drift_usd", "Redis budget counter minus the Postgres ledger", ["team"]
)
EXPIRED = Counter("gateway_reservations_expired", "Reservations never settled, after a crash")
