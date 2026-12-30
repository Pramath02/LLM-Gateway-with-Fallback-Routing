<p align="center">
  <img src="docs/assets/banner.svg" alt="LLM Gateway: one endpoint, every model, automatic failover" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing/actions/workflows/ci.yml"><img src="https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <img src="https://img.shields.io/badge/python-3.13-3776AB?logo=python&logoColor=white" alt="Python 3.13">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/Redis-FF4438?logo=redis&logoColor=white" alt="Redis">
  <img src="https://img.shields.io/badge/Postgres-4169E1?logo=postgresql&logoColor=white" alt="Postgres">
  <img src="https://img.shields.io/badge/Grafana-F46800?logo=grafana&logoColor=white" alt="Grafana">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#see-it-survive-an-outage">Demo</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#results">Results</a> ·
  <a href="docs/SPEC.md">Specification</a>
</p>

---

When every application calls an AI provider directly, a provider outage breaks all of them, nobody can say which team spent what, and one runaway loop can burn a month's budget.

LLM Gateway is a single OpenAI-compatible endpoint that sits in between. Applications change one URL and get:

- **Failover.** If OpenAI fails, Anthropic answers the same request, then a local model. The caller sees a normal reply.
- **Budgets that hold.** Money is reserved before a request runs, so even hundreds at once cannot overspend.
- **Fair limits.** Each team has its own request and token allowance.
- **Full visibility.** Every request is traced, and every dollar has an owner.

## Quick start

You need Docker with Compose. No API keys are required: the stack includes a simulator that speaks the OpenAI, Anthropic and Ollama formats.

```bash
git clone https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing.git
cd LLM-Gateway-with-Fallback-Routing
docker compose up --build -d --wait
```

Create a team with a $10 monthly budget, and a key for it:

```bash
TEAM=$(curl -s localhost:8080/admin/v1/teams \
  -H "Authorization: Bearer local-admin" -H "Content-Type: application/json" \
  -d '{"name": "search", "monthly_budget_usd": "10"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')

KEY=$(curl -s localhost:8080/admin/v1/keys \
  -H "Authorization: Bearer local-admin" -H "Content-Type: application/json" \
  -d "{\"team_id\": \"$TEAM\", \"name\": \"laptop\"}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["key"])')
```

Then ask something:

```bash
curl -i localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -d '{"model": "smart", "messages": [{"role": "user", "content": "Hello!"}]}'
```

Or use the OpenAI library you already have:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key=KEY)
```

## See it survive an outage

```bash
python3 scripts/demo.py
```

This sends steady traffic, takes the primary provider down, brings it back, and then runs a team out of budget. Clients see no failures during the outage:

```
2. The primary goes down. Clients should not notice.
    1167 x 200  fake-anthropic/backup
   failed: 0
```

<p align="center">
  <img src="docs/assets/failover.png" alt="Grafana dashboard: answers shift from the primary to the backup during the outage, then return" width="100%">
</p>

| Open | To see |
|---|---|
| [localhost:3000](http://localhost:3000) | Grafana dashboards: health, providers, teams |
| [localhost:16686](http://localhost:16686) | Each request's path, in Jaeger |
| [localhost:8080/docs](http://localhost:8080/docs) | API reference |
| [localhost:9090/alerts](http://localhost:9090/alerts) | Alert rules, in Prometheus |

## How it works

```mermaid
flowchart LR
    A[Your apps] -->|OpenAI format| G
    subgraph G[LLM Gateway]
        direction LR
        L[Reserve from<br/>limits and budget] --> R[Try providers<br/>in order] --> S[Settle the<br/>real cost]
    end
    G --> O[OpenAI]
    G --> N[Anthropic]
    G --> M[Ollama]
    L <--> K[(Redis)]
    S --> K --> P[(Postgres<br/>ledger)]
    G -.-> T[Prometheus, Jaeger,<br/>Grafana]
```

### Failover, without mixed-up answers

Switching providers halfway through a streamed answer would join two different answers together. So the gateway may switch only **until the first token reaches the caller**.

```mermaid
sequenceDiagram
    participant App
    participant Gateway
    participant Primary
    participant Backup
    App->>Gateway: Chat request
    Gateway->>Primary: Attempt 1
    Primary--xGateway: 503
    Note over App,Gateway: Nothing sent yet, so switching is safe
    Gateway->>Backup: Attempt 2
    Backup-->>Gateway: First token
    Gateway-->>App: First token
    Note over App,Gateway: Committed to Backup from here
    Backup-->>App: Rest of the answer
```

If a provider dies after that point, the stream ends with an error and without `[DONE]`, so a partial answer is never mistaken for a complete one.

Not every failure leads to a switch. Outages, overload and rate limits do. A malformed request goes back to the caller, and so does a safety refusal: trying providers until one agrees would make the gateway a way around safety rules.

### Budgets, without a race

A request's cost is unknown until it ends. If 100 requests check the balance at the same moment, all of them see money that only one can spend. The gateway works like a card payment at a hotel:

1. **Reserve** the most the request could cost, in one atomic Redis script.
2. **Run** it.
3. **Settle** the real cost, and give the rest back.

If a gateway crashes in between, its reservations expire by themselves.

The reasoning behind each decision, including what was left out, is in the [specification](docs/SPEC.md).

## Results

Measured on an Apple M1 laptop, with the whole stack and the load generator sharing 2 CPUs:

| Test | Result |
|---|---|
| Delay added before calling the provider, at 200 requests/s | 99% under 2 ms |
| Primary provider down, at 200 requests/s | 4,001 of 4,001 requests succeeded |
| 1,000 streams open at once on one replica | 3,689 of 3,689 completed |
| 500 simultaneous requests against a budget for 50 | Exactly 50 admitted |

[The plan](docs/PLAN.md#results) has the conditions, the caveats and the bugs these tests found.

> [!NOTE]
> All testing so far used the simulator. The catalog for real providers follows their documentation but has not yet been run with live accounts.

## Using real providers

```bash
cp .env.example .env      # add the API keys you have
GATEWAY_CATALOG=./catalog.live.yaml docker compose up --build -d --wait
```

[`catalog.live.yaml`](catalog.live.yaml) lists models, prices and fallback order. It is checked in full at startup, so a mistake stops the gateway with an explanation instead of breaking a request later.

```yaml
routes:
  fast:
    targets:
      - { model: anthropic/claude-haiku-5-5, first_token_timeout_s: 20 }
      - { model: openai/gpt-6-luna, first_token_timeout_s: 20 }
      - { model: ollama/qwen3:4b, first_token_timeout_s: 60 }
```

Ask for `fast` to get fallback, or for `openai/gpt-6-luna` to get exactly that model.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Docker.

```bash
docker compose up -d --wait redis postgres        # used by the integration tests
uv run pytest                                     # all tests
uv run ruff check . && uv run pyright             # lint and types
uv run lint-imports                               # architecture rules
SCENARIO=outage docker compose run --rm load      # or: steady, streams, baseline
```

```
src/gateway/
  domain/       core types: messages, errors, money
  providers/    one adapter for each vendor's format
  routing/      planning, failover, circuit breaker
  limits/       rate limits and budgets, with Redis scripts
  ledger/       teams, keys and usage, in Postgres
  api/          HTTP endpoints
src/fake_provider/   the simulator
```

<details>
<summary><b>Settings</b></summary>

| Variable | Default | Purpose |
|---|---|---|
| `GATEWAY_HOST`, `GATEWAY_PORT` | `127.0.0.1`, `8080` | Where to listen |
| `GATEWAY_CATALOG_PATH` | `catalog.yaml` | Providers, models and routes |
| `GATEWAY_REDIS_URL` | `redis://localhost:6379/0` | Limits and budgets |
| `GATEWAY_DATABASE_URL` | local Postgres | Teams, keys and the ledger |
| `GATEWAY_ADMIN_TOKEN` | unset | Turns on the admin API |
| `GATEWAY_REPLICAS` | `1` | Splits limits between replicas while Redis is down |
| `GATEWAY_DRAIN_DELAY_S` | `0` | Time for load balancers to notice a shutdown |
| `GATEWAY_OTLP_ENDPOINT` | unset | Where to send traces |

</details>
