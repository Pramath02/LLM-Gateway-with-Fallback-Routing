# Build Plan

The design is in [SPEC.md](SPEC.md). This is the order to build it in, and how to know each step is done.

## Approach

- **Build a thin end-to-end path first**, then add depth. Every milestone leaves something that runs.
- **Build the fake provider before the real ones.** Failover cannot be developed against providers that rarely fail on demand.
- **Add telemetry from the first milestone.** It is how the later ones get debugged.
- **A milestone is done when its exit test passes in CI**, not when the code is written.

## Stack

| Concern | Choice |
|---|---|
| Runtime and packaging | Python 3.13, `uv` |
| Web | FastAPI, Uvicorn |
| Upstream HTTP | `httpx2` |
| Limits | Redis with Lua scripts |
| Ledger | Postgres, SQLAlchemy Core, Alembic |
| Telemetry | OpenTelemetry, `prometheus-client`, Grafana |
| Quality | `ruff`, `pyright` strict, `pytest`, `hypothesis`, `testcontainers`, `import-linter` |
| Load | k6 |

## Milestones

### M0: Foundation

- Project skeleton, linting, strict typing, CI
- Compose file with the gateway, Prometheus, Jaeger and Grafana
- Typed configuration and catalog validation
- Health endpoints and one trace visible end to end

**Exit test:** a fresh clone starts with one command, and an invalid catalog stops startup with a readable error.

### M1: One request, end to end

- Canonical request, response and chunk types
- Fake provider with scriptable faults
- OpenAI adapter, always streaming upstream
- `/v1/chat/completions` in both modes

**Exit test:** the official OpenAI SDK works unmodified against the gateway, and a client disconnect cancels the upstream call.

### M2: Three providers

- Anthropic adapter, including tool calls and usage
- Ollama adapter with explicit context size
- Error classification and capability filtering

**Exit test:** the same contract suite passes for all three adapters, including a multi-turn tool conversation.

### M3: Failover

- Planner and executor with the commit point
- Four timeouts under one shared deadline
- Circuit breaker, cooldowns and retry budget
- Failover metrics and attempt spans

**Exit test:** every row of the failure table (SPEC §5.2) has a test. With the primary down, success stays at or above 99.9%. A mid-stream failure never produces `[DONE]`.

This is the core of the project and deserves the most care.

### M4: Teams, limits and budgets

- Redis and Postgres added to the compose file
- Gateway keys and admin API
- Atomic admission and settlement scripts
- Usage stream, ledger writer and reconciliation check
- Behaviour when Redis is unavailable

**Exit test:** 500 concurrent requests against a budget that covers 50 never exceed it. Killing a replica mid-request releases its reservation. Replaying the usage stream changes nothing in the ledger.

### M5: Operations

- Three Grafana dashboards and alert rules, provisioned from files
- Graceful shutdown
- Load tests, profiling and fixes

**Exit test:** SPEC §10 targets are measured and published, including any that were missed. A rolling restart under load drops no streams.

### M6: Presentation

- README with architecture, quick start and measured results
- Scripted demo: send traffic, kill the primary, watch Grafana show failover with no client errors, then exhaust a budget
- Short design notes on the commit point and on reserve-and-settle

**Exit test:** someone new can run the demo from the README, with no API keys.

## Dependencies

```
M0 ─► M1 ─► M2 ─► M3 ─► M5 ─► M6
       └────────► M4 ───┘
```

M4 needs only M1, so it can move earlier if budgets matter more than failover.

If scope has to shrink, cut in this order: the Redis outage fallback, reconciliation, then the third dashboard. Do not cut the fake provider, the commit point or atomic admission. Without them this is a thin wrapper around an HTTP client.

## Risks

| Risk | Response |
|---|---|
| Translation bugs in streamed tool calls | Contract tests from recorded streams, before M3 builds on them |
| Python misses the latency target | Measure from M1. Profile first, then consider moving the hot path to Go. |
| Provider APIs change | Vendor formats stay inside adapters; a scheduled job runs a small live smoke test |
| Prices go stale | Prices live in the catalog with a date; compare against provider invoices |
| Scope grows | The "Not in v1" list in the spec is binding until M6 |

## Results

Measured on 2026-12-31 on an Apple M1 laptop. The gateway, the simulator, Redis, Postgres, monitoring and the load generator shared a virtual machine with 2 CPUs and 3 GB of memory. Each run lasted 20 to 40 seconds.

| Target | Result |
|---|---|
| Added latency p50 under 5 ms, p99 under 20 ms, at 200 requests/s | **Met.** 99% under 2 ms once warm |
| Success at least 99.9% with the primary down | **Met.** 4,001 of 4,001 |
| 1,000 concurrent streams on one replica | **Met.** 3,689 of 3,689 completed, using one full CPU core |
| Budget holds under concurrency | **Met.** 500 simultaneous requests, exactly the 50 affordable ones admitted |
| Restart drops no streams | **Partly shown.** 50 of 50 live streams finished while one replica shut down. A rolling restart of several replicas was not tested. |

Things worth knowing beside those numbers:

- "Added latency" is the time before the provider is called. End to end, a request through the gateway took 2.8 ms at the median and 26 ms at p99. An earlier run straight to the simulator took 1.2 ms and 3.7 ms.
- A freshly started replica is slower. In the first run after a start, about 1% of requests waited more than 100 ms.
- 1,000 streams is close to the ceiling of one replica on this hardware. Add replicas beyond that.

### What testing found

| Found by | Problem | Fix |
|---|---|---|
| 500-request budget test | One failed connection in a burst looked like a Redis outage, which suspended budgets and admitted 450 requests | Queue for connections, retry once, make admission repeatable |
| Limiter tests | Free models made the script subtract `-0`, which Redis rejects | Handle zero explicitly |
| 1,000-stream test | The default limit of 1,024 open files failed 88% of requests | Raise the limit, and warn when it is low |
| Outage load test | The breaker took too long to open after healthy traffic | Shorten its window from 30 s to 10 s |
| Demo | Requests blocked only by reservations were told not to retry | Return 429 for those, 402 only when the money is spent |

### Not yet verified

- **Real provider accounts.** All testing used the simulator. `catalog.live.yaml` follows the providers' documentation but has not been run with real keys.
- **Several replicas** behind a load balancer. The limiter is tested with two instances sharing Redis; whole gateways are not.
