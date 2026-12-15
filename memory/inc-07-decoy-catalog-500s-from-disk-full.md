# INC-07: Catalog Thumbnail Endpoint 500s (Scratch Disk Full)

Root cause: Ephemeral `/tmp` scratch volume filled to 100% with leaked resize artifacts, causing S3 upload helpers to fail with misleading upstream 500 errors.
Fix: Clean temporary files in a context manager and mount a periodic tmpwatch sweep.

## Symptoms
- `catalog` `/resize` returned HTTP 500s with generic object-storage write failure messages, resembling an external bucket outage.
- Object storage health dashboard was green; `df -h` on the catalog node showed `/tmp` at 100% utilization.

## Resolution
Cleared orphaned files and moved scratch work into `tempfile.TemporaryDirectory()`.
