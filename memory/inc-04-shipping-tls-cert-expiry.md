# INC-04: Shipping Label Generator 502 Errors on Carrier Handshake

Root cause: Intermediate TLS certificate in the carrier API client truststore expired at 00:00 UTC.
Fix: Update the CA bundle secret and reload the shipping worker truststore.

## Symptoms
- `shipping` `/labels` returned HTTP 502 on 100% of external carrier requests.
- Outbound TLS handshake logs showed `CERTIFICATE_VERIFY_FAILED` immediately at midnight UTC.

## Resolution
Rotated the bundled CA chain and added a 30-day certificate expiration alert.
