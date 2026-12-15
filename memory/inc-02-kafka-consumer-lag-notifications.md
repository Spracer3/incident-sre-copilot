# INC-02: Notifications Worker Queue Lag and Batch Retries

Root cause: Poison-pill payload in email-events topic lacked schema validation and caused infinite consumer group rebalance retries.
Fix: Route malformed records to a dead-letter topic after 3 attempts and skip invalid UTF-8 headers.

## Symptoms
- `notifications` consumer lag climbed past 40,000 messages over 12 minutes.
- Worker heap steadily grew as unacknowledged batch buffers accumulated before rebalance timeouts.

## Resolution
Drained the offending offset to the dead-letter topic and deployed schema guardrails at the producer boundary.
