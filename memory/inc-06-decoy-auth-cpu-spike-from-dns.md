# INC-06: Auth Token Verification Slowdown (DNS Resolver Throttling)

Root cause: Local DNS resolver throttled outbound JWKS refresh lookups, causing synchronous retry loops that appeared as JWT crypto CPU saturation.
Fix: Cache JWKS public keys in memory for 1 hour with stale-while-revalidate and increase DNS UDP socket pool.

## Symptoms
- `auth` `/verify` latency jumped to 2.8s and CPU rose, initially suggesting heavy RSA signature verification.
- Packet traces revealed repeated 500ms DNS lookup timeouts preceding every slow verification span.

## Resolution
Added in-process JWKS caching so verification no longer blocks on periodic DNS resolution.
