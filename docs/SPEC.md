# LLM Gateway: Technical Specification

Status: implemented. Build order and results are in [PLAN.md](PLAN.md).

## 1. What this is

A proxy that every LLM request in an organisation goes through. Applications call one OpenAI-compatible endpoint with a gateway key. The gateway decides whether the team may make the call, picks a provider, recovers when that provider fails, and records what it cost.

It makes four promises, and the design follows from them:

1. **A provider outage is not an application outage.** Failover happens inside the request.
2. **A team cannot spend past its budget**, even with many requests in flight at once.
3. **The client always knows what happened.** Every response says which model served it, and a truncated answer is never presented as a complete one.
4. **The gateway is not the bottleneck.** Its overhead is measured and has a target.

### Goals for v1

- `POST /v1/chat/completions`, streaming and non-streaming, including tool calls
- OpenAI, Anthropic and Ollama behind one interface
- Ordered fallback chains with circuit breaking
- Per-team request limits, token limits and monthly budgets
- Traces, metrics, provisioned Grafana dashboards and alerts
- A full demo that runs with no API keys

### Not in v1

| Excluded | Reason |
|---|---|
| Semantic caching | Returns wrong answers on near-miss prompts. It needs per-use-case evaluation, not a global switch. |
| Load balancing across providers | Breaks provider prompt caching, which costs more than it saves (§5.1). |
| Admin web UI | Grafana covers reading. An admin API covers writing. |
| Embeddings, images, audio, Responses API | Each is another translation surface. Chat has to be right first. |
| Extended thinking passthrough | Anthropic's signed thinking blocks have no place in the OpenAI message format. |

## 2. Key decisions

| # | Decision | Why | Cost we accept |
|---|---|---|---|
| D1 | Python and FastAPI | The work is almost all waiting on network I/O, and Python makes translation code quick to change. | Go would have better tail latency and memory use. Revisit if §10 targets are missed. |
| D2 | OpenAI wire format as the public API | Existing SDKs work after changing `base_url`. | Provider-specific features need explicit extensions. |
| D3 | Raw `httpx2`, not provider SDKs | The SDKs retry internally by default. Hidden retries under our own multiply load and break deadlines. | We maintain the wire types ourselves. |
| D4 | Postgres, in addition to Redis | Money needs a durable, queryable ledger. Redis is for fast decisions, not records. | One more service to run. |
| D5 | One process per container | Prometheus scrapes, breakers and connection pools stay coherent. Scale with replicas. | More containers. |
| D6 | One Redis primary, no Cluster | Admission is one atomic script over several keys. | Redis is a scaling ceiling, though a distant one. |

## 3. Architecture

```
 client (any OpenAI SDK)
    │
    ▼
┌──────────────────────── gateway replica ────────────────────────┐
│ auth ─► validate ─► plan route ─► admit ─► execute ─► settle    │
│                         │           │         │          │      │
│                    catalog +     Redis     breaker    Redis     │
│                    capabilities  (1 call)  + adapter  (1 call)  │
└───────────────────────────────────────────────┬──────────┬──────┘
                                                │          │ usage stream
                         OpenAI · Anthropic · Ollama       ▼
                                                    ledger writer ─► Postgres

 OTLP traces ─► Jaeger                /metrics ─► Prometheus ─► Grafana
```

### Request lifecycle

1. **Authenticate.** Resolve the key to a team, from an in-process cache where possible.
2. **Validate** the body and resolve the model name to a route.
3. **Plan.** Remove targets that cannot serve this request: missing capability, or context window too small.
4. **Admit.** One Redis script checks every limit and reserves tokens and money.
5. **Execute.** Walk the remaining targets until one commits (§5).
6. **Settle.** Replace the reservation with actual usage and emit a usage event.

Settlement runs in a task shielded from cancellation. A client that disconnects still pays for what it used.

### Layout

```
src/gateway/
  main.py            app factory and lifespan (pools, telemetry, draining)
  config.py          typed settings and catalog loading
  api/               chat, models, admin, health, error rendering
  domain/            canonical request/response/chunk types, errors, money
  providers/         base protocol, openai, anthropic, ollama
  service.py         one request, from admission to settlement
  routing/           planner, executor, breaker, retry budget
  limits/            admission, settlement, lua/
  ledger/            stream consumer, repositories, migrations
  telemetry/         tracing, metrics
src/fake_provider/   provider simulator
tests/               unit, contract, integration, load
deploy/              prometheus and grafana configuration
```

`domain/` imports nothing from the other packages. Only `providers/` knows any vendor's format. An import-linter rule enforces both in CI.

## 4. API

### Endpoints

| Endpoint | Purpose |
|---|---|
| `POST /v1/chat/completions` | Main path |
| `GET /v1/models` | Routes and models this key may use |
| `GET /healthz` | Process is alive. Checks no dependencies. |
| `GET /readyz` | Ready for traffic. Fails while draining. |
| `GET /metrics` | Prometheus. Internal network only. |
| `/admin/v1/teams`, `/keys`, `/usage` | Management, with a separate admin credential |

`/healthz` ignores Redis on purpose. Otherwise a Redis blip would make the orchestrator restart every healthy replica.

### Model names

- **Route**, such as `smart` or `fast`: a named chain with fallback.
- **Pinned**, such as `anthropic/<model-id>`: exactly that model, with no fallback. Evaluations and reproducible jobs need this, because a fallback is a change in model behaviour.

### Response headers

| Header | Meaning |
|---|---|
| `x-gateway-request-id` | Matches the trace and ledger |
| `x-gateway-served-by` | The `provider/model` that answered |
| `x-gateway-attempts` | Number of upstream attempts |
| `x-gateway-dropped-params` | Tuning parameters the target does not support |
| `x-ratelimit-*`, `retry-after` | Remaining allowance |

The `model` field in the body is also the model that actually answered.

### Errors

Errors use the OpenAI error shape. Status codes are chosen with client SDK behaviour in mind, because those SDKs automatically retry 429 and 5xx.

| Situation | Status | Note |
|---|---|---|
| Bad gateway key | 401 | |
| Model not allowed for team | 403 | |
| Invalid request | 400 | |
| Request larger than the team's whole token bucket | 413 | A 429 here would be retried forever and never succeed |
| Rate limited | 429 | With an accurate `retry-after` |
| Budget spent | 402 | Not 429, since retrying cannot help |
| Budget held by requests in progress | 429 | Most reservations are partly returned, so a retry may succeed |
| Every target failed | 503 | With `x-should-retry: false`; we have already retried |
| Provider rejected **our** credentials | 502 if no fallback | Never 401, which would tell the client its own key is wrong |

## 5. Routing and failover

### 5.1 Order

Targets are tried in configured order, not round-robin. Provider prompt caches are per provider and per model, so spreading a conversation across providers makes every turn pay full input price and lose the latency benefit. Staying on the primary is cheaper and faster.

### 5.2 What each failure means

The central rule: **fail over when another target could plausibly succeed, and never otherwise.**

| Failure | Next step | Counts against breaker |
|---|---|---|
| Connection error, 500, 502, 503, 504 | Next target | Yes |
| Anthropic 529 (overloaded) | Next target | Yes |
| No first token before the timeout | Next target | Yes |
| 429, rate limited | Next target; cool down for `retry-after` | No, the provider is healthy |
| 429, OpenAI `insufficient_quota` | Next target; long cooldown and alert | No |
| 401, 403, 404 from provider | Next target; long cooldown and alert | No, our configuration is wrong |
| 400, invalid request | Return to client | No |
| 400, context length exceeded | Next target **with a larger window**, else return | No |
| Content policy refusal | Return to client | No |
| Client disconnected | Cancel upstream and settle | No |

A refusal does not trigger failover. Trying providers until one agrees would turn the gateway into a safety bypass.

### 5.3 Streaming and the commit point

Once a token has reached the client, switching models would splice two different answers together. So each request has a **commit point**: the first chunk carrying content or a tool call.

- **Before it**, the gateway holds back even the HTTP status line. Failures are invisible to the client and failover is free.
- **After it**, failover is forbidden. On failure the gateway sends an SSE error event and closes **without** `[DONE]`, so the client can tell the answer is incomplete.

Role-only chunks and provider pings do not commit. The cost is that response headers arrive with the first token, so client header timeouts must exceed the route deadline.

### 5.4 Timeouts

A single timeout cannot separate a dead provider from a long answer. There are four, configurable per target:

| Timeout | Starting value | Detects |
|---|---|---|
| Connect | 2 s | Unreachable host |
| First token | 15 s; 60 s for Ollama | Stuck provider. Ollama may be loading a model. |
| Between chunks | 20 s | Stalled stream |
| Whole request | 120 s | Everything else |

The whole-request deadline is shared by all attempts. An attempt does not start unless enough time remains for it to succeed.

Non-streaming requests have no visible first token, so upstream calls **always stream** and the gateway assembles the response. That gives the same fast failure detection in both modes. The client of a non-streaming request sees nothing until the end, so its commit point is the complete answer, and even a late failure can be hidden.

### 5.5 Preventing retry storms

- Each target is tried once per request, so failover never multiplies the load on any one provider.
- With only one eligible target, it gets one retry with full jitter.
- A retry budget caps those repeats at 20% of recent requests per replica, with a small reserve for low traffic.

Failover itself has no budget. Capping it would refuse requests in the first seconds of an outage, before the breaker opens, which is when failover matters most.

### 5.6 Circuit breaker

One per target, with the usual closed, open and half-open states.

- Opens at a 50% failure rate over 10 s, given at least 10 samples. Without that minimum, one failure at 3 a.m. opens it.
- Stays open for 15 s, doubling to a maximum of 2 minutes.
- Half-open admits exactly **one** probe.

Breaker state is **local to each replica**. Failures can be specific to one replica's network, and local state adds no Redis call. Rate-limit cooldowns are **shared through Redis**, because provider quotas belong to the whole account.

If every target is open, the gateway tries the first one anyway. A breaker should not turn a possible success into a certain failure.

## 6. Limits and budgets

### 6.1 The problem

A request's cost is unknown until it finishes. Checking "spent < limit" and charging afterwards lets 100 concurrent requests all pass with one cent left. The solution is **reserve, then settle**, as with a card authorisation.

### 6.2 Admission

One Lua script, one round trip, all or nothing:

```
now = redis TIME                          -- never the replica's clock
release expired reservations
refill the request and token buckets
if any bucket is short       -> deny, with retry_after
if spent + worst_case > budget            -> deny, spent
if spent + reserved + worst_case > budget -> deny, try again soon
deduct from buckets, add reservation      -- only after every check passes
```

The script recognises a request it has already admitted, so it can be repeated if only the reply was lost.

Separate checks would leak: a request passing the first and failing the second has already consumed the first.

The two limits are deliberately different:

| | Token rate limit | Budget |
|---|---|---|
| Purpose | Smooth out load | Protect money |
| Reserves | Input + **expected** output | Input + **maximum** output |
| Can overshoot | Yes, the bucket goes negative and recovers | No, apart from input estimation error and attempts abandoned before a failover |

Using maximum output for the token limit would throttle teams that set a high `max_tokens` and rarely use it.

Details that matter:

- If the client omits `max_tokens`, the gateway sets the route's default. Without a cap there is no worst case to reserve.
- The reservation covers the **most expensive eligible target**, so failover never needs a second admission.
- Budget keys include the period (`budget:{team}:2027-01`), so monthly resets need no scheduled job. A request belongs to the UTC month in which it was admitted.

### 6.3 Estimating input tokens

The estimate is characters divided by a per-model ratio, adjusted by a moving average of actual counts, plus a safety margin. It avoids running a tokenizer because that burns CPU on the event loop, exact tokenizers do not exist for every provider, and settlement corrects the number anyway. Images use a fixed per-model estimate.

### 6.4 Settlement

One script, run once per request ID:

1. Remove the reservation and add the actual cost
2. Return unused tokens to the bucket, or charge the excess
3. Append a usage event to a Redis Stream

Because these are atomic, the counter and the event cannot disagree. A consumer writes events to Postgres in batches with a unique constraint on the attempt, so redelivery is harmless.

Cost is the **sum over all attempts**. An attempt abandoned for slowness may still be billed. Where a provider reported no usage, the figure is estimated and marked `estimated`.

If a replica crashes, its reservations expire after the request deadline plus a margin. The real cost of those requests is lost from the ledger; a metric counts them. This is bounded by what was in flight.

### 6.5 Representing money

- Prices are `Decimal`, per million tokens.
- Totals are integer **nano-dollars**. Redis Lua numbers are doubles, exact only to 2^53, which is about $9M in nano-dollars. Pico-dollars would lose precision past about $9,000.
- Rounding happens once per attempt, upwards.
- Each ledger row stores the prices it used, so a price change never rewrites history.

Cached tokens are an easy way to get costs wrong. OpenAI's `prompt_tokens` **includes** cached tokens, while Anthropic's `input_tokens` **excludes** them. Adapters normalise to four separate counts: uncached input, cache read, cache write and output.

### 6.6 When Redis is down

Failing closed turns a cache outage into a total outage. Failing open removes spending protection. The compromise:

- Rate limits fall back to in-process buckets sized at `limit / replicas`.
- Budgets go unenforced for a 60 s grace period, then requests get 503.
- Usage events wait in a bounded memory buffer and are replayed on recovery.
- An alert fires immediately.

Because an outage suspends budgets, a false alarm is costly. Bursts queue for a connection instead of failing, and one failed call is retried before an outage is declared.

## 7. Provider adapters

```python
class ProviderAdapter(Protocol):
    def stream(
        self, req: ChatRequest, target: Target, timeouts: Timeouts
    ) -> AsyncIterator[Chunk]: ...
```

Adapters translate and classify errors. They do not retry, choose routes or touch limits. Adding a provider means one file plus contract tests.

### Anthropic translation

| OpenAI format | Anthropic format |
|---|---|
| `system` / `developer` messages | Top-level `system` |
| `max_tokens` optional | Required |
| `tool` role messages | `tool_result` blocks in a `user` message; consecutive ones merged |
| `tool_calls[].function.arguments` (JSON string) | `tool_use.input` (object) |
| Streamed argument fragments | `input_json_delta` events |
| `finish_reason`: `stop`, `length`, `tool_calls` | `end_turn` or `stop_sequence`, `max_tokens`, `tool_use` |
| Usage in one final chunk | Split between `message_start` and `message_delta` |

Extended thinking is a compromise. Current models think before answering, but the OpenAI format has nowhere to return that reasoning, so it is not carried across tool calls. Anthropic accepts this, at some cost in quality.

Two more traps: OpenAI only streams usage when `stream_options.include_usage` is set, so the gateway always sets it. Anthropic can send an `error` event inside a 200 response, so status codes alone are not enough.

### Ollama

Uses the native `/api/chat` endpoint, to control the context size. Ollama can silently truncate prompts that exceed its configured context, so the adapter sets `num_ctx` explicitly and the planner enforces it. Its price is zero, but usage is still recorded.

### Unsupported features

- **Changes meaning** (tools, images, JSON schema): the target is removed from the plan. If none remain, the client gets a 400 naming the feature.
- **Only tunes output** (`seed`, some sampling settings): dropped and reported in `x-gateway-dropped-params`.

Nothing is dropped silently. The catalog can also name parameters a particular model rejects, since models from one provider differ.

## 8. Configuration and data

The catalog is a YAML file in version control, so model and price changes are reviewed. It is validated fully at startup, and an invalid file stops the process.

```yaml
providers:
  anthropic: { kind: anthropic, base_url: https://api.anthropic.com, api_key_env: ANTHROPIC_API_KEY }

models:
  anthropic/<model-id>:
    context_window: <tokens>
    max_output: <tokens>
    capabilities: [tools, vision, json_schema]
    unsupported_params: [temperature]
    price_per_mtok: { input: "<usd>", cache_read: "<usd>", cache_write: "<usd>", output: "<usd>" }

routes:
  smart:
    deadline_s: 120
    default_max_tokens: 2048
    targets:
      - anthropic/<model-id>
      - openai/<model-id>
      - { model: ollama/<model-id>, first_token_timeout_s: 60 }
```

Model IDs, limits and prices must be copied from provider documentation when the catalog is written, with the date noted.

### Postgres

| Table | Main columns |
|---|---|
| `teams` | id, name, requests/min, tokens/min, monthly budget, allowed routes |
| `api_keys` | id, team_id, secret hash, created, expires, revoked |
| `usage_events` | request_id, attempt (unique together), team, key, route, provider, model, four token counts, cost, prices used, status, estimated, latencies, time |

`usage_events` is append-only. Redis budget counters can be rebuilt from it, and a scheduled check compares the two.

## 9. Security

- Keys look like `gw_<key-id>_<secret>` with a 256-bit random secret, shown once.
- Secrets are stored as SHA-256 and compared in constant time. Slow hashes such as bcrypt protect guessable passwords; here they would only add latency to every call.
- Key lookups are cached for 30 s. Revocation is broadcast through Redis, and the cache lifetime bounds the delay if a message is missed.
- Prompts and completions are **never logged by default**.
- Provider keys come from the environment and are redacted from logs and traces.
- Client headers are not forwarded upstream, apart from an explicit allowlist.
- Request body size is capped before parsing.

## 10. Observability and targets

### Metrics

| Metric | Labels |
|---|---|
| `gateway_requests_total` | route, team, outcome |
| `gateway_attempts_total` | provider, model, result |
| `gateway_failovers_total` | route, from, to, reason |
| `gateway_overhead_seconds` | phase |
| `gateway_time_to_first_token_seconds` | provider, model |
| `gateway_tokens_total` | team, model, kind |
| `gateway_cost_usd_total` | team, model |
| `gateway_budget_used_ratio` | team |
| `gateway_breaker_state` | provider, model |
| `gateway_limit_rejections_total` | team, limit |
| `gateway_ledger_lag_seconds` | none |

Request IDs, key IDs and user IDs are never labels. They would create unbounded time series; they belong in traces.

### Traces

One root span per request, with child spans for admission, each attempt and settlement. A failed-over request shows as sibling attempt spans, which makes the failure obvious at a glance. Attributes follow the OpenTelemetry GenAI conventions, pinned to a version since they are still changing.

### Dashboards

1. **Service health:** success rate, overhead, time to first token, saturation
2. **Providers:** errors by class, breaker state, failover flow
3. **Teams:** spend against budget, tokens, rejections

### Alerts

Alerts cover symptoms: success rate burning its error budget, a whole route failing, provider credentials rejected, Redis fallback active, ledger lag, and a team at 80% of budget. A single breaker opening is not a page. That is the system working.

### Targets

These were set before building and then measured.

| Target | Value |
|---|---|
| Added latency before the upstream call, p50 / p99 | 5 ms / 20 ms |
| Sustained load per replica at that latency | 200 requests/s |
| Concurrent streams per replica | 1,000 |
| Success rate with the primary provider fully down | ≥ 99.9% |
| Budget overshoot under concurrent load | No more than input estimation error |

Results are in [PLAN.md](PLAN.md#results).

## 11. Operational behaviour

- **Shutdown:** on SIGTERM, fail `/readyz`, stop accepting requests, finish active streams up to the deadline, flush settlements and telemetry, then exit. The orchestrator's grace period must exceed the request deadline.
- **Connections:** one long-lived HTTP pool per provider, so TLS handshakes are not paid per request. Pool size is explicit, and waiting for a connection has its own short timeout.
- **Open files:** a stream holds two, one for the client and one for the provider. The common default of 1,024 fails at about 500 streams. The gateway raises its limit at startup and warns if it cannot.
- **Backpressure:** a slow client slows the upstream read. Chunks are never buffered without limit.
- **Proxies:** streaming responses set `Cache-Control: no-cache` and `X-Accel-Buffering: no`. Otherwise nginx may hold tokens back.

## 12. Testing

| Layer | Covers |
|---|---|
| Unit | Error classification, breaker transitions, cost calculation, planner |
| Property-based | For any interleaving of admit, settle and expire: spend plus reservations never exceeds the budget, and settling twice equals settling once |
| Contract | Recorded provider streams, including split UTF-8, fragmented tool arguments and mid-stream errors |
| Integration | Real Redis and Postgres in containers |
| End to end | The official OpenAI SDK pointed at the gateway |
| Load | §10 targets, against the fake provider |

The **fake provider** is a small server that speaks each vendor's format and misbehaves on command: refuse connections, return 429 or 529, stall before the first token, or die mid-stream. It makes failures reproducible, load tests free, and the demo runnable without API keys.

## 13. Open questions

1. Should budgets support a soft limit that moves a team to a cheaper route instead of rejecting requests?
2. Do any clients need per-key limits below the team level?
3. How long should `usage_events` be kept before being rolled up?

None of these blocks v1.
