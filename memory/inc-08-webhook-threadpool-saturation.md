# INC-08: Webhook Dispatcher Queue Stalls After Env Override

Root cause: Deployment manifest override accidentally set `DISPATCH_MAX_WORKERS=2` instead of `24`, starving concurrent outbound callbacks.
Fix: Restore `DISPATCH_MAX_WORKERS=24` in the service deployment configuration and redeploy.

## Symptoms
- `webhook` delivery latency jumped 10x and worker queue-wait timeouts logged `"no available worker slot"`.
- Upstream endpoints were healthy and fast; saturation occurred strictly inside the dispatcher worker semaphore.

## Resolution
Diffed the latest deployment config values, restored `DISPATCH_MAX_WORKERS`, and drained the backlog within 90 seconds.
