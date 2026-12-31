"""Opt-in API instance correlation for an authorized preproduction gateway."""

import os
import re
from hashlib import sha256

from starlette.datastructures import Headers, MutableHeaders

NONCE = "X-Oncall-Probe-Nonce"
RECEIPT = "X-Oncall-Probe-Instance"
READ_PATHS = {"/live", "/api/aiops/workspace", "/api/aiops/jobs"}
UID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def receipt(uid, release, nonce, path):
    """Detect stale cache entries and routing mistakes. This is not authentication."""
    return sha256(f"oncall-v1|{uid}|{release}|{nonce}|{path}".encode()).hexdigest()


class FleetIdentityMiddleware:
    def __init__(self, app):
        self.app = app
        self.uid = os.environ.get("ONCALL_PROBE_POD_UID", "")
        self.release = os.environ.get("ONCALL_PROBE_RELEASE", "")
        self.enabled = bool(
            re.fullmatch(UID, self.uid) and re.fullmatch("[a-z0-9-]{1,40}", self.release)
        )

    async def __call__(self, scope, receive, send):
        path = scope.get("path")
        if not (
            self.enabled
            and scope["type"] == "http"
            and scope["method"] == "GET"
            and path in READ_PATHS
        ):
            return await self.app(scope, receive, send)
        values = Headers(scope=scope).getlist(NONCE)
        if len(values) != 1 or not re.fullmatch("[0-9a-f]{32}", values[0]):
            return await self.app(scope, receive, send)

        async def respond(message):
            if message["type"] == "http.response.start" and message["status"] == 200:
                headers = MutableHeaders(scope=message)
                headers[RECEIPT] = receipt(self.uid, self.release, values[0], path)
                headers["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, receive, respond)
