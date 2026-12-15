# INC-01: Cart Service Latency Spike During Cache Stampede

Root cause: Redis maxmemory cap was lowered to 64MB, triggering continuous LRU eviction and cache misses on hot session keys.
Fix: Restore Redis maxmemory to 512MB and add request coalescing around session hydration.

## Symptoms
- `cart` p95 response time rose from 35ms to 950ms during peak browsing.
- Downstream `session-store` read IOPS jumped 8x despite unchanged traffic volume.

## Resolution
Verified `evicted_keys` counter climbing in Redis metrics, restored `maxmemory`, and confirmed cache hit ratio recovered above 94%.
