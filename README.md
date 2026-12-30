<p align="center">
  <img src="docs/assets/banner.svg" alt="LLM Gateway: one endpoint, every model, automatic failover" width="100%">
</p>

<p align="center">
  <a href="https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing/actions/workflows/ci.yml"><img src="https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <img src="https://img.shields.io/badge/python-3.13-3776AB?logo=python&logoColor=white" alt="Python 3.13">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/types-pyright%20strict-blue" alt="Strictly typed with pyright">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#roadmap">Roadmap</a> ·
  <a href="docs/SPEC.md">Specification</a>
</p>

---

When every application calls an AI provider directly, a provider outage breaks all of them, nobody can say which team spent what, and one runaway loop can burn a month's budget.

LLM Gateway is a single OpenAI-compatible endpoint that sits in between. It is being designed to:

- **Survive outages.** When a provider fails, the request moves to the next one, and the caller never notices.
- **Cap spending.** Team budgets hold even with hundreds of requests in flight.
- **Share fairly.** Request and token limits stop one team from starving the rest.
- **Show its work.** Every request can be traced, and every dollar has an owner.

> [!NOTE]
> **Under active development.** The foundation is running. Chat, failover and budgets are next; the [roadmap](#roadmap) shows exactly what works today.

## Quick start

You need Docker with Compose. No API keys are required.

```bash
git clone https://github.com/Pramath02/LLM-Gateway-with-Fallback-Routing.git
cd LLM-Gateway-with-Fallback-Routing
docker compose up --build
```

Then ask the gateway what it can serve:

```bash
curl localhost:8080/v1/models
```

| Open | To see |
|---|---|
| [localhost:8080/docs](http://localhost:8080/docs) | Interactive API reference |
| [localhost:16686](http://localhost:16686) | The path of each request, in Jaeger |
| [localhost:9090](http://localhost:9090) | Raw metrics, in Prometheus |
| [localhost:3000](http://localhost:3000) | Grafana, connected to Prometheus |

## How it works

```mermaid
flowchart LR
    A[Your apps] -->|OpenAI format| G
    subgraph G[LLM Gateway]
        direction LR
        L[Check limits<br/>and budget] --> R[Pick a<br/>provider] --> S[Record<br/>cost]
    end
    G --> O[OpenAI]
    G --> N[Anthropic]
    G --> M[Ollama]
    G -.-> T[Traces and metrics]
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

### Routes

Applications ask for a route such as `smart`. The [catalog](catalog.yaml) decides which models serve it, and in what order:

```yaml
routes:
  smart:
    targets:
      - fake/primary   # first choice
      - fake/backup    # used when the first fails
```

The catalog is checked in full at startup. A mistake stops the gateway with an explanation, before it can affect a request.

The reasoning behind each design choice, including what was left out and why, is in the [specification](docs/SPEC.md).

## Roadmap

| | Milestone | Delivers |
|:-:|---|---|
| ✅ | Foundation | Validated catalog, health checks, tracing, metrics, one-command stack |
| ⬜ | One request, end to end | Streaming chat, and a fake provider that fails on command |
| ⬜ | Three providers | OpenAI, Anthropic and Ollama behind one format |
| ⬜ | Failover | Fallback chains, circuit breakers, retry limits |
| ⬜ | Teams and budgets | API keys, rate limits, spending caps, cost ledger |
| ⬜ | Operations | Dashboards, alerts, load-test results |

Each milestone has a test that decides when it is finished. See the [build plan](docs/PLAN.md).

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
uv run gateway                                  # start on localhost:8080
uv run pytest                                   # test
uv run ruff check . && uv run pyright           # lint and type-check
```

| Setting | Default | Purpose |
|---|---|---|
| `GATEWAY_HOST` | `127.0.0.1` | Address to listen on |
| `GATEWAY_PORT` | `8080` | Port to listen on |
| `GATEWAY_CATALOG_PATH` | `catalog.yaml` | Models and routes |
| `GATEWAY_OTLP_ENDPOINT` | unset | Where to send traces |
