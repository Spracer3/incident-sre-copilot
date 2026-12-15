# INC-09: Brief Latency Blip During Log Rotation (Transient Noise)

Root cause: Scheduled log-rotation compression caused a 15-second disk I/O blip with zero application errors; transient noise, no action needed.
Fix: No action needed; confirm metrics returned to baseline and close alert as benign.

## Symptoms
- Single 20-second p95 bump to 410ms across edge nodes at 03:00 UTC.
- Error rate stayed 0.0%, zero restarts, no recent deploys, and latency returned to 45ms on the next scrape.

## Resolution
Confirmed normal operation across all services and closed without intervention.
