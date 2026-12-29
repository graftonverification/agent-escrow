"""Run with: python -m proxy  (from the agent-escrow root directory)

Local development entry point: defaults to ESCROW_MODE=dev and listens on
localhost only.  With ESCROW_HOST it listens elsewhere, but not without API
keys: everybody would be admin.  Set ESCROW_RELOAD=1 for auto-reload — but note that a reload
restarts the server and rejects every action still waiting for review.
For production use the Docker image (uvicorn, ESCROW_MODE=production).
"""

import os
import sys

import uvicorn

from . import settings

os.environ.setdefault("ESCROW_MODE", "dev")

host = os.environ.get("ESCROW_HOST", "").strip() or "127.0.0.1"
try:
    settings.refuse_open_access(host)
except settings.ConfigError as exc:
    sys.exit(str(exc))

uvicorn.run(
    "proxy.main:app",
    host=host,
    port=int(os.environ.get("ESCROW_PORT", "4000")),
    reload=os.environ.get("ESCROW_RELOAD") == "1",
    # No access log: it would write the ?api_key= of /api/events (the app logs its own events).
    access_log=False,
    # Held requests would otherwise block shutdown for the whole hold timeout.
    timeout_graceful_shutdown=5,
)
