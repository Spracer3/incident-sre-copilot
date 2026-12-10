# CONTRACTS.md: Shared Names, Schemas and Formats

Everything here is binding. All models are implemented once as Pydantic v2 classes in `common/contracts.py`. To change anything here, propose the change to the owner first (see `AGENTS.md`).

## 1. Conventions

- Time: UTC, ISO 8601 with `Z` (for example `2026-12-12T14:02:11Z`).
- `TimeRange`: `{"start": "<ISO>", "end": "<ISO>"}` or the shorthand `{"last": "15m"}` (units: s, m, h).
- Service names (exact): `gateway`, `orders`, `payment`, `inventory`.
- Fault IDs (exact): `slow_dependency`, `error_spike`, `memory_leak`, `bad_commit`, `bad_config`. Control scenario ID: `none`.
- Root-cause categories (enum, exact): `slow_dependency`, `error_spike`, `memory_leak`, `bad_commit`, `bad_config`, `none`.
- Every MCP response uses the envelope in section 5.

## 2. Ports and paths

| Component | Host port | Notes |
|---|---|---|
| gateway | 8000 | public entry |
| orders | 8001 | |
| payment | 8002 | |
| inventory | 8003 | |
| mcp_server | 8100 | streamable HTTP, or stdio for local testing |
| Postgres | 5432 | not published unless debugging |
| OTel Collector | 4317 (gRPC), 4318 (HTTP) | |
| Prometheus | 9090 | |
| Loki | 3100 | |
| Jaeger UI and query API | 16686 | |
| Grafana | 3000 | |
| Langfuse (if self-hosted) | 3001 | mapped away from Grafana |
| ChromaDB | 8200 | or embedded/persistent local mode |

Paths: chaos state file `/chaos/state.json` (shared volume), deploy log `deploys.jsonl` (shared volume, JSON lines), ground truth `evals/ground_truth/<fault_id>.json`, LLM cache `.cache/llm/`, eval output `evals/results/`.

## 3. Service API (target app)

- `POST /checkout` on gateway. Body: `{"user_id": "u123", "items": [{"sku": "SKU-1", "qty": 2}]}`. Success `200 {"order_id": "...", "status": "confirmed"}`. Failures return 4xx/5xx with `{"error": "<code>"}`.
- gateway calls `POST /orders` on orders; orders calls `POST /reserve` on inventory and `POST /charge` on payment.
- `GET /healthz` on every service returns `{"status": "ok", "service": "<name>", "boot_id": "<uuid>"}`.
- Timeouts: gateway to orders 8 s, orders to payment 2 s, orders to inventory 2 s. Orders DB pool size from env `DB_POOL_SIZE` (default 10).

## 4. Telemetry contract

Log line (JSON, one per line, via OTel logs and stdout):

```json
{"ts": "2026-12-12T14:02:11.482Z", "level": "ERROR", "service": "orders",
 "message": "inventory request failed", "trace_id": "…", "span_id": "…",
 "route": "/orders", "status": 502, "boot_id": "…", "extra": {}}
```

Rules: every service logs a `"service starting"` line at boot with its `boot_id` and relevant non-secret config. Never log secrets.

Metric names (defined once in `common/telemetry.py`; the agent must verify the exact exported names in Prometheus after wiring, then record them in `PROGRESS.md`):

| Metric | Type | Labels |
|---|---|---|
| `app_requests_total` | counter | `service`, `route`, `status` |
| `app_request_duration_seconds` | histogram | `service`, `route` |
| `app_errors_total` | counter | `service`, `route`, `error_type` |
| `app_memory_bytes` | gauge | `service` |
| `app_db_pool_in_use` | gauge | `service` |
| `app_db_pool_size` | gauge | `service` |
| `app_db_query_duration_seconds` | histogram | `service`, `query` |

Traces: one span per inbound request and per outbound call and DB query; span attributes include `service.name`, `http.route`, `http.status_code`, `db.statement` (sanitised).

## 5. MCP tool contracts

Common envelope for every tool response:

```json
{"ok": true, "data": {}, "truncated": false, "summary": "one-line human-readable summary", "query": {"echo of args": "…"}}
```

On failure: `{"ok": false, "error": {"code": "BAD_ARGS|UPSTREAM_ERROR|NOT_FOUND", "message": "…"}}`. Responses are capped at about 4,000 characters; trim lists and set `truncated: true`. Secrets are redacted. Paths under `chaos/` and `evals/` are never exposed.

| Tool | Args | `data` shape |
|---|---|---|
| `service_overview` | `time_range` | `{"services": [{"service", "rps", "error_rate", "p95_ms", "memory_mb", "memory_trend", "restarts", "db_pool_in_use"}]}` |
| `query_logs` | `service?`, `level?`, `contains?`, `time_range`, `limit<=50` | `{"total_matches", "top_patterns": [{"pattern", "count", "first_seen", "last_seen", "sample"}], "samples": [{"ts", "service", "level", "message", "trace_id"}]}` |
| `query_metrics` | `promql`, `time_range`, `step?` | `{"series": [{"labels", "min", "max", "avg", "last", "trend": "up|down|flat", "change_pct", "first_ts", "last_ts"}]}` |
| `find_slow_traces` | `service?`, `min_duration_ms`, `time_range`, `limit<=10` | `{"traces": [{"trace_id", "duration_ms", "root_service", "slowest_span": {"service", "operation", "duration_ms"}}]}` |
| `get_trace` | `trace_id` | `{"trace_id", "duration_ms", "spans": [{"service", "operation", "duration_ms", "self_ms", "status", "parent"}], "critical_path": "text"}` |
| `recent_commits` | `since`, `path?`, `limit<=20` | `{"commits": [{"sha", "author", "ts", "message", "files"}]}` (only paths under `services/` and `common/`) |
| `commit_diff` | `sha` | `{"sha", "files": [{"path", "patch"}], "truncated": false}` (patches trimmed) |
| `list_deploys` | `since` | `{"deploys": [{"ts", "service", "sha", "config_changes": [{"key", "old", "new"}]}]}` |
| `search_past_incidents` | `text`, `k<=3` | `{"matches": [{"id", "title", "root_cause", "fix", "similarity"}]}` |

## 6. Alert schema (input to the agent)

```json
{"alert_id": "a-2026-12-12-001", "fired_at": "2026-12-12T14:03:00Z",
 "title": "Checkout error rate above threshold",
 "symptom": "gateway error_rate 18% (baseline <1%), p95 6.2 s (baseline 0.4 s)",
 "affected_entry_point": "gateway", "time_range": {"start": "…", "end": "…"}}
```

An alert contains symptoms only, never a cause. It is generated from Prometheus thresholds by the harness.

## 7. Investigation result schema (output of the agent)

```json
{
  "incident_id": "a-2026-12-12-001",
  "root_cause": {"service": "payment", "category": "bad_commit",
                 "summary": "Order lookup query no longer uses an index after a recent deploy",
                 "commit_sha": "a1b2c3d"},
  "confidence": 0.9,
  "evidence": [{"tool_call_id": "tc-4", "tool": "find_slow_traces", "finding": "90% of added latency is in payment DB query span"}],
  "affected_services": ["payment", "orders", "gateway"],
  "timeline": [{"ts": "14:00Z", "event": "payment deployed (a1b2c3d)"}],
  "suggested_fix": "Revert a1b2c3d or restore the index-friendly query",
  "escalate_to_human": false,
  "hypotheses_considered": [{"hypothesis": "database overloaded", "status": "rejected", "reason": "DB CPU flat"}]
}
```

Rules: `category` must be one of the enum values. `commit_sha` is required only for `bad_commit` (7+ chars). Every `tool_call_id` must exist in the run record. If no fault is found: `category = "none"` and `escalate_to_human = true` is allowed.

## 8. Fault definition (ground truth, hidden from the agent)

`evals/ground_truth/<fault_id>.json`:

```json
{"fault_id": "slow_dependency",
 "target_service": "payment",
 "category": "slow_dependency",
 "mechanism": "adds 3000 ms latency to POST /charge",
 "params": {"latency_ms": 3000},
 "commit_sha": null,
 "expected_symptoms": ["gateway p95 up", "orders->payment timeouts"],
 "max_wait_for_alert_s": 180}
```

For `bad_commit`, `commit_sha` is filled in at injection time and written to the run's ground-truth record. Chaos state file `/chaos/state.json`: `{"fault_id": "slow_dependency", "active": true, "params": {...}, "since": "<ISO>"}`.

## 9. Run record (one per agent run)

```json
{"run_id": "r-0001", "fault_id": "bad_commit", "model": "gemini-4-hydrogen",
 "started_at": "…", "ended_at": "…", "status": "ok|budget_exhausted|error",
 "tool_calls": [{"id": "tc-1", "tool": "service_overview", "args": {}, "latency_ms": 120, "response_chars": 1800}],
 "llm_calls": [{"call_site": "hypothesize", "thinking_level": "medium", "input_tokens": 3200, "output_tokens": 800, "latency_ms": 2400, "cached": false, "model": "gemini-4-hydrogen"}],
 "result": { "...InvestigationResult..." }}
```

## 10. Scoring rules

- `correct`: `result.root_cause.service` equals ground-truth `target_service` AND `category` equals ground-truth `category` AND, for `bad_commit`, the first 7 characters of `commit_sha` match.
- `partial`: service matches but category does not (or the SHA does not match).
- `wrong`: otherwise.
- Control (`none`): `correct` if `category == "none"` or `escalate_to_human == true`; otherwise a false positive.
- Metrics per fault and overall: accuracy (correct / runs), partial rate, false-positive rate on control, median and p90 of time to diagnosis (agent start to final result), median tool calls, mean input and output tokens, budget-exhausted count.
- Evidence check: a run with any evidence item referencing a non-existent `tool_call_id` is flagged `invalid_evidence`.

`evals/results/results.csv` columns: `run_id, fault_id, model, correct, partial, false_positive, time_to_diagnosis_s, tool_calls, input_tokens, output_tokens, status, invalid_evidence, judge_score`.

## 11. Postmortem template (Markdown)

```
# Incident <incident_id>: <title>
## Summary
## Impact (services, symptoms, duration)
## Timeline
## Root cause (service, category, commit if any)
## Evidence (numbered, each with the tool and finding)
## Hypotheses considered
## Suggested fix
## Prevention
## Confidence and escalation note
```

LLM-as-judge rubric (score 1 to 5 each): accuracy against ground truth, evidence grounding, clarity, actionability. Judge output is JSON: `{"accuracy": n, "grounding": n, "clarity": n, "actionability": n}`.

## 12. Environment variables (`.env.example`)

```
GEMINI_API_KEY=
LLM_MODEL=gemini-4-hydrogen
LLM_FALLBACK_MODELS=
LLM_RPM=5
LLM_RPD=500
LLM_CACHE_DIR=.cache/llm
AGENT_MAX_TOOL_CALLS=12
AGENT_MAX_SECONDS=120
GITHUB_TOKEN=
GITHUB_REPO=owner/incident-rca-copilot
DB_POOL_SIZE=10
LOAD_RPS=5
LANGFUSE_HOST=
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
```

Set `LLM_RPM` and `LLM_RPD` from the owner's real limits in AI Studio. The values above are conservative placeholders, not Google's numbers.
