// Load tests, run against the simulator so that they cost nothing.
//
//   docker compose run --rm load                      200 requests/s
//   SCENARIO=outage docker compose run --rm load      the same, with the primary down
//   SCENARIO=streams docker compose run --rm load     1,000 streams open at once
//   SCENARIO=baseline docker compose run --rm load    no gateway, for comparison

import http from "k6/http";
import { check } from "k6";

const GATEWAY = "http://gateway:8080";
const PROVIDER = "http://fake-provider:9100";
const JSON_BODY = { "content-type": "application/json" };
const scenario = __ENV.SCENARIO || "steady";

const steady = {
  executor: "constant-arrival-rate",
  rate: Number(__ENV.RATE || 200),
  timeUnit: "1s",
  duration: __ENV.DURATION || "40s",
  preAllocatedVUs: 100,
  maxVUs: 500,
};
const streams = {
  executor: "ramping-vus",
  startVUs: 0,
  stages: [
    { duration: "15s", target: Number(__ENV.STREAMS || 1000) },
    { duration: "25s", target: Number(__ENV.STREAMS || 1000) },
  ],
  gracefulStop: "20s",
};

export const options = {
  scenarios: { [scenario]: scenario === "streams" ? streams : steady },
  thresholds: { checks: ["rate>=0.999"] },
  summaryTrendStats: ["med", "p(95)", "p(99)", "max"],
};

function admin(path, body) {
  const headers = { ...JSON_BODY, authorization: `Bearer ${__ENV.GATEWAY_ADMIN_TOKEN}` };
  return http.post(`${GATEWAY}/admin/v1/${path}`, JSON.stringify(body), { headers }).json();
}

function behave(model, behaviour) {
  http.put(`${PROVIDER}/control/${model}`, JSON.stringify(behaviour), { headers: JSON_BODY });
}

export function setup() {
  http.del(`${PROVIDER}/control`);
  if (scenario === "outage") behave("primary", { mode: "server_error" });
  if (scenario === "streams") behave("primary", { words: 50, chunk_delay_s: 0.2 });
  const team = admin("teams", {
    name: `load-${Date.now()}`,
    monthly_budget_usd: "100000",
    requests_per_minute: 1000000,
    tokens_per_minute: 1000000000,
  });
  return admin("keys", { team_id: team.id, name: "load" }).key;
}

export default function (key) {
  const direct = scenario === "baseline";
  const url = `${direct ? `${PROVIDER}/v1` : `${GATEWAY}/v1`}/chat/completions`;
  const body = {
    model: direct ? "primary" : "smart",
    stream: scenario === "streams" || direct,
    messages: [{ role: "user", content: "Summarise the history of the transistor. ".repeat(20) }],
  };
  const headers = { ...JSON_BODY, authorization: `Bearer ${key}` };
  const response = http.post(url, JSON.stringify(body), { headers, timeout: "60s" });
  if (response.status !== 200) console.warn(`${response.status} ${response.error}`);
  check(response, {
    "complete answer": (r) =>
      r.status === 200 && (body.stream ? r.body.includes("[DONE]") : r.json("choices.0.finish_reason") === "stop"),
  });
}

export function teardown() {
  http.del(`${PROVIDER}/control`);
}
