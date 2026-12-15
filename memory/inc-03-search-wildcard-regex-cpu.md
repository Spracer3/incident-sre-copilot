# INC-03: Search Endpoint Slowdown After Wildcard Filter Change

Root cause: Recent search parser release switched prefix matching to unanchored case-insensitive regex backtracking across product descriptions.
Fix: Revert the regex predicate and restore trigram prefix matching on the catalog index.

## Symptoms
- `search` `/v1/query` p95 climbed from 40ms to 1.4s immediately after release `v2.18.4`.
- Error rate remained near zero until client read timeouts began firing under load.

## Resolution
Correlated deploy timestamp with `search` CPU saturation, rolled back the parser commit, and added query latency benchmarks to CI.
