"""Budgets for read-only engine snapshots, independent of actuation deadlines.

Full-corpus state/catalog responses can be tens of megabytes. A one-second
sensor-write budget caused client cancellation and server TLS broken pipes.
This is a per-I/O inactivity timeout, not an end-to-end execution deadline.
No retries or TLS policy changes are introduced.
"""

import httpx

# Keep connection/pool/write failures prompt. Read-only snapshots may wait for
# the serialized engine actor and transfer a full corpus. Match the existing
# inventory read budget; never use this for POST/PATCH/DELETE operations.
ENGINE_SNAPSHOT_TIMEOUT = httpx.Timeout(connect=2.0, read=30.0, write=2.0, pool=2.0)
