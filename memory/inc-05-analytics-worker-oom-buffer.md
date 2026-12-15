# INC-05: Analytics Exporter Container Restarts During Nightly Rollup

Root cause: Unbounded in-memory dictionary retained uncompressed parquet row buffers across requests until the 512Mi container limit triggered OOM kills.
Fix: Stream row chunks directly to disk in 10MB slices and clear per-job buffers in a finally block.

## Symptoms
- `analytics` RSS rose monotonically at ~4MB per export call before sudden SIGKILL restarts.
- New container startup logs repeated every 4 minutes with fresh process IDs.

## Resolution
Replaced full-table buffering with streaming chunks and verified flat RSS across a full nightly batch.
