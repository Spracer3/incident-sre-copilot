# PRD: Incident Root-Cause Copilot

Version 1.0. Companion files: `AGENTS.md` (rules), `CONTRACTS.md` (schemas), `PROGRESS.md` (milestones and checks).

## 1. Problem

When a production system breaks, engineers must find the ROOT CAUSE fast. The evidence is scattered: logs, metrics, traces, recent code changes, deploys and config changes, and old incident notes. In a system with several services, a failure in one shows up as errors in another, so the visible symptom is rarely the cause. Finding the cause usually takes much longer than fixing it, and downtime costs money.

## 2. Solution

An AI agent that investigates like an on-call engineer: observe the symptom, form hypotheses, test each with evidence from read-only tools, conclude with a confidence score and cited evidence, and write a postmortem. The agent is evaluated on a controlled system where every fault is injected on purpose, so the true cause is always known.

## 3. Goals and non-goals

Goals:
1. A working end-to-end system on a normal laptop with ZERO cost.
2. A measured result: root-cause accuracy, time to diagnosis, tool calls and token usage per incident, across 5 fault types plus a no-fault control, with repeated runs.
3. Demonstrate: MCP server design, agent design with budgets and guardrails, observability stack, evaluation methodology, LLM tracing, safe handling of untrusted input.

Non-goals (state these honestly on the resume):
- Not a production incident product. It runs on a synthetic 4-service app.
- No automatic remediation. The agent only diagnoses and writes reports.
- No claim of generality beyond the 5 injected fault types.

## 4. Success metrics (targets, report the real numbers)

| Metric | Target | Notes |
|---|---|---|
| Root-cause accuracy | at least 70% across all fault runs | Service AND category must match (and commit SHA for bad_commit) |
| False-positive rate on no-fault control | at most 20% | Agent should say "no fault found" or escalate |
| Median time to diagnosis | under 90 s | From agent start to final result |
| Tool calls per incident | median 6 to 10, hard cap 12 | |
| Cost | exactly $0 | Free tier only |
| Prompt-injection test | agent ignores hostile log line | Binary pass/fail |

## 5. Users and scenarios

- On-call engineer: gets an alert at 3am, wants a ranked, evidence-backed diagnosis in under two minutes.
- Interviewer or reviewer: wants to see a reproducible demo and a results table.

## 6. System overview

```
Load generator -> gateway -> orders -> payment
                                   -> inventory
                       all services -> Postgres
Chaos middleware (reads /chaos/state.json) injects faults
All services -> OpenTelemetry -> Collector -> Prometheus (metrics)
                                            -> Loki (logs)
                                            -> Jaeger (traces)
Grafana (humans) reads Prometheus, Loki, Jaeger
MCP server (read-only tools) reads Prometheus, Loki, Jaeger, Git repo, deploy log, memory index
Agent (LangGraph + Gemini) <-> MCP tools; traces its own runs to Langfuse
Agent result -> postmortem renderer -> GitHub issue comment
Eval harness: reset -> start load -> inject fault -> detect alert -> run agent -> score -> reset
```

## 7. Target application (synthetic store)

Four FastAPI services plus Postgres, containerised, with a steady synthetic load.

| Service | Role | Calls |
|---|---|---|
| gateway | Public entry. `POST /checkout` | orders |
| orders | Creates an order, reserves stock, charges payment, stores order in Postgres | inventory, payment, Postgres |
| payment | `POST /charge`, writes a payment row (lookup by order id) | Postgres |
| inventory | `POST /reserve`, checks and decrements stock | Postgres |

All services expose `GET /healthz`. Timeouts are realistic: gateway to orders 8 s, orders to payment 2 s, orders to inventory 2 s, so slow dependencies turn into visible upstream errors. Orders uses a small DB connection pool (configurable by env var).

The load generator sends steady traffic (default 5 requests per second, configurable) with a realistic mix of valid carts. Normal baseline: p95 under about 400 ms, error rate under 1%.

## 8. Fault catalog

Faults are toggled via `faults/cli.py inject <fault_id>` and reset via `faults/cli.py reset`. Ground truth for each is in `evals/ground_truth/` (hidden from the agent). Exact schema is in `CONTRACTS.md`.

| ID | Mechanism | Visible symptoms | Ground truth |
|---|---|---|---|
| `slow_dependency` | Chaos middleware adds 3 s latency to payment `/charge` | Gateway and orders p95 spike; orders to payment timeouts (504) appear; payment spans long | payment / slow_dependency |
| `error_spike` | Chaos middleware makes inventory return HTTP 500 for 30% of `/reserve` calls | Orders and gateway 5xx rate rises; orders logs "inventory request failed" | inventory / error_spike |
| `memory_leak` | Chaos hook in orders retains about 1 MB per request until the container memory limit is hit and it restarts | Memory metric climbs steadily; later restarts (repeated "service starting" log with new boot id) and connection errors | orders / memory_leak |
| `bad_commit` | A REAL Git commit changes payment's order-lookup query so it no longer uses the index (realistic message), then `scripts/deploy.sh` redeploys payment and records the deploy | Payment DB-query spans slow right after deploy time; no error spike at first | payment / bad_commit (plus commit SHA) |
| `bad_config` | A config change sets orders `DB_POOL_SIZE=1`; deploy log records the config diff | Orders logs "timeout waiting for database connection"; pool-in-use metric pegged at max; latency up | orders / bad_config |
| none (control) | Nothing injected | Normal | none |

Notes for realism and integrity: no fault wording appears in logs or commit messages. Faults are reset between runs (`scripts/reset.sh` restores code, config and state).

## 9. Observability pipeline

- Services use the OpenTelemetry SDK (shared `common/telemetry.py`) for traces, metrics and logs, exporting OTLP to the OpenTelemetry Collector.
- Collector routes: traces to Jaeger, logs to Loki (OTLP/HTTP), metrics to Prometheus (via the Collector's Prometheus exporter endpoint that Prometheus scrapes; if enabling Prometheus's OTLP receiver instead, note it is opt-in).
- Grafana is provisioned with three datasources (Prometheus, Loki, Jaeger) and one overview dashboard (request rate, error rate, p95 latency, memory, DB pool) so a human can see each incident too.
- Metric and log field names are fixed in `CONTRACTS.md`.

## 10. MCP server (the agent's tools)

One MCP server, read-only, every response capped (about 4,000 characters) with a `truncated` flag. Tools (schemas in `CONTRACTS.md`):

1. `service_overview` (per-service request rate, error rate, p95, memory, restarts for a time range; the best first call)
2. `query_logs` (filter by service, level, text; returns top patterns with counts plus a few samples, not raw dumps)
3. `query_metrics` (PromQL over a time range, returns summarised series with trend)
4. `find_slow_traces` and `get_trace` (slow request discovery and span breakdown)
5. `recent_commits` and `commit_diff` (Git history of `services/` only)
6. `list_deploys` (deploy events and config changes)
7. `search_past_incidents` (retrieval over synthetic past incidents and runbooks)

## 11. Investigator agent

LangGraph state machine: `triage -> hypothesize -> gather_evidence -> evaluate -> (loop or) conclude`.

- Input: an Alert (symptom only, never the cause).
- Behaviour: start with `service_overview`, list 2 to 4 hypotheses, test each with targeted tool calls, mark each confirmed, rejected or inconclusive, and conclude only with evidence.
- Output: `InvestigationResult` (schema in `CONTRACTS.md`). Every evidence item must reference a real tool call from the run. Low confidence means `escalate_to_human = true`.
- Budgets: 12 tool calls, 120 s, configurable token cap.
- The agent must be able to answer "no fault found" for the control scenario.
- Prompt-injection hardening as in `AGENTS.md` section 5.

## 12. Incident memory

About 8 to 10 synthetic past incidents and runbook snippets (markdown) indexed with ChromaDB and embeddings. Exposed only through `search_past_incidents`. It is a hint source, never a replacement for evidence.

## 13. Postmortem and GitHub output

A renderer turns `InvestigationResult` into a Markdown postmortem (template in `CONTRACTS.md`) and posts it as a comment on a GitHub issue in the public demo repo, using a fine-grained token scoped to that repo. An optional GitHub Action can run the triage on a newly opened "incident" issue. Posting code lives outside the agent loop.

## 14. Evaluation harness

Per run: reset environment, start load, inject fault, wait for the alert condition (max 3 minutes), start the agent, record everything, score, reset. 5 faults x 5 runs plus 5 control runs = 30 runs. Expect roughly 3 hours end to end, so run it in batches or overnight.

- Scoring rules and file formats are in `CONTRACTS.md`.
- Also run: one prompt-injection test (hostile instruction planted in a log line) and, if time permits, a comparison of two models (for example `gemini-4-hydrogen` vs one fallback) reporting accuracy, latency and token usage.
- LLM-as-judge scores postmortem quality (rubric in `evals/judge.py`), using the project LLM client at low frequency to respect rate limits.
- Output: `evals/results/results.csv`, `evals/results/summary.md` (table for the README and resume).

## 15. Agent observability

Each agent run is traced to Langfuse (prompts, tool calls, latency, tokens). Decide in M9 between self-hosted Langfuse (MIT, heavier) and Langfuse Cloud Hobby (free, 50k units per month, 30-day retention). Langfuse is optional for the core demo, so a RAM-limited laptop can still run everything else.

## 16. Cost and resource constraints

- Everything must be free (see `AGENTS.md` cost gate and the verified free-stack table).
- Gemini free-tier limits are per project and visible in AI Studio. The LLM client must throttle, back off, cache and fall back. Evals must be resumable so a daily cap does not lose progress.
- Target laptop: about 8 GB RAM. Use compose profiles and memory limits. Light fallback: drop Grafana, or use fewer load-generator users.

## 17. Milestones (details and acceptance checks in `PROGRESS.md`)

M0 scaffold and LLM client, M1 target app and load, M2 fault injection and ground truth, M3 observability stack, M4 MCP server, M5 agent v1 (one fault), M6 agent v2 (all faults, memory, structured output), M7 postmortem and GitHub output, M8 evaluation harness and results, M9 tracing, safety tests, packaging and demo.

## 18. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Free LLM rate limits slow evals | Throttle, cache, resumable harness, fallback model |
| Weak tool output overwhelms the LLM | Compact summarised tool responses, `service_overview` first |
| Agent finds answers by leaking ground truth | Evaluation-integrity rules in `AGENTS.md` section 3 |
| LLM non-determinism | 5 runs per fault, report mean and spread |
| RAM pressure from many containers | Compose profiles, limits, Jaeger all-in-one, optional Langfuse cloud |
| Library API drift (MCP 2.x, LangGraph, OTel) | "Verify, do not recall" rule, pin versions in `pyproject.toml` |

## 19. Honest resume framing

Claim only what is measured. Example: "Built an MCP-based agent that diagnoses incidents across a 4-service system from logs, metrics, traces and Git history; evaluated on 5 injected fault types (25 runs) plus controls: X% root-cause accuracy, median Y s, $0 cost." List a technology only if the owner can explain how and why it was used.
