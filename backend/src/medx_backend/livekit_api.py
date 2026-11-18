"""The few LiveKit server API calls the backend makes (DESIGN.md C7, S1-R33), over Twirp with httpx.

- `create_dispatch`: `AgentDispatchService/CreateDispatch`, so the Voice Agent joins a new session's room;
- `list_dispatch`: `AgentDispatchService/ListDispatch`, to check whether an earlier, unanswered
  CreateDispatch went through before sending it again;
- `delete_room`: `RoomService/DeleteRoom`, so a call ends when its session does.

Each call is a POST of JSON to `{server API URL as http(s)}/twirp/<service>/<method>` with a
short-lived HS256 token signed with the API secret. The dispatch calls carry a `roomAdmin` grant for
that one room; `DeleteRoom` needs `roomCreate` (LiveKit's rule). The secret never leaves this
process, and errors keep only status codes and exception types, never bodies or tokens.

The server API URL is MEDX_LIVEKIT_INTERNAL_URL, or MEDX_LIVEKIT_URL when that is unset. They differ
inside compose: the browser's ws://localhost:7880 is the backend's own container there, so the backend
needs LiveKit's service name (http://livekit:7880). Join tokens always carry MEDX_LIVEKIT_URL.

LiveKit has no idempotency key for CreateDispatch. The outbox's `request_id` goes in the
`X-Request-ID` header for tracing; duplicates are avoided by `list_dispatch` before a retry. A room
that doesn't exist yet (Twirp `not_found`, HTTP 404) has no dispatches: `list_dispatch` returns [].
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx
import jwt

TOKEN_TTL_S = 600
TIMEOUT_S = 10.0


class LiveKitError(Exception):
    """A failed call. `code` is safe to store: `http <status>` or an exception type. `ambiguous` means
    the server may have acted on the request (a timeout after sending, a 5xx). `twirp_code` is the
    Twirp error code from the body (e.g. `not_found`), if it had one; never the message."""

    def __init__(self, code: str, *, ambiguous: bool, status: int | None = None, twirp_code: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.ambiguous = ambiguous
        self.status = status
        self.twirp_code = twirp_code

    @property
    def not_found(self) -> bool:
        """LiveKit said the room (or other object) doesn't exist: Twirp `not_found`, or a 404 that isn't
        Twirp's `bad_route` (a wrong URL)."""
        return self.twirp_code == "not_found" or (self.status == 404 and self.twirp_code != "bad_route")


TWIRP_CODE = re.compile(r"^[a-z_]{1,32}$")


def _twirp_code(r: httpx.Response) -> str | None:
    """The Twirp error code of a failed answer, only if it looks like one (lowercase words)."""
    try:
        code = r.json().get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, str) and TWIRP_CODE.fullmatch(code) else None


def http_url(url: str) -> str:
    """ws://host -> http://host and wss://host -> https://host; http(s) stays."""
    for ws, http in (("wss://", "https://"), ("ws://", "http://")):
        if url.startswith(ws):
            return http + url[len(ws):]
    return url


class LiveKitServer:
    def __init__(
        self, url: str, api_key: str, api_secret: str, *, client: httpx.AsyncClient | None = None,
        timeout: float = TIMEOUT_S,
    ) -> None:
        self.base = http_url(url).rstrip("/")
        self._api_key = api_key
        self._api_secret = api_secret
        # No environment proxies and no redirects: the token goes only to the configured server.
        self._client = client or httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)

    async def aclose(self) -> None:
        await self._client.aclose()

    def token(self, video: dict[str, Any]) -> str:
        now = int(time.time())
        claims = {"iss": self._api_key, "sub": "medx-backend", "nbf": now - 5, "exp": now + TOKEN_TTL_S,
                  "video": video}
        return jwt.encode(claims, self._api_secret, algorithm="HS256")

    async def _call(self, path: str, body: dict, video: dict[str, Any], request_id: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token(video)}", "Content-Type": "application/json"}
        if request_id:
            headers["X-Request-ID"] = request_id
        try:
            r = await self._client.post(f"{self.base}/twirp/{path}", content=json.dumps(body), headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol, httpx.InvalidURL) as e:
            raise LiveKitError(type(e).__name__, ambiguous=False) from None  # nothing reached the server
        except httpx.HTTPError as e:
            raise LiveKitError(type(e).__name__, ambiguous=True) from None
        if r.status_code >= 400:
            raise LiveKitError(f"http {r.status_code}", ambiguous=r.status_code >= 500, status=r.status_code,
                               twirp_code=_twirp_code(r))
        try:
            out = r.json()
        except ValueError:
            raise LiveKitError("bad_json", ambiguous=True, status=r.status_code) from None
        return out if isinstance(out, dict) else {}

    async def create_dispatch(self, *, room: str, agent_name: str, metadata: str, request_id: str) -> dict:
        """The created dispatch (`id`, `agent_name`, `room`, `metadata`)."""
        return await self._call(
            "livekit.AgentDispatchService/CreateDispatch",
            {"room": room, "agent_name": agent_name, "metadata": metadata},
            {"roomAdmin": True, "room": room}, request_id,
        )

    async def list_dispatch(self, *, room: str) -> list[dict]:
        """The room's dispatches. A room that doesn't exist has none (an earlier CreateDispatch that failed
        before LiveKit made the room left nothing to find)."""
        try:
            out = await self._call("livekit.AgentDispatchService/ListDispatch", {"room": room},
                                   {"roomAdmin": True, "room": room})
        except LiveKitError as e:
            if e.not_found:
                return []
            raise
        found = out.get("agent_dispatches", out.get("agentDispatches")) or []
        return [d for d in found if isinstance(d, dict)]

    async def delete_room(self, *, room: str, request_id: str) -> None:
        """Delete the room, ending any call in it. A room that doesn't exist counts as deleted."""
        try:
            await self._call("livekit.RoomService/DeleteRoom", {"room": room}, {"roomCreate": True}, request_id)
        except LiveKitError as e:
            if not e.not_found:
                raise


def dispatch_field(d: dict, snake: str, camel: str) -> Any:
    """A field of a dispatch in either JSON spelling (Twirp may answer with proto names or lowerCamelCase)."""
    return d.get(snake, d.get(camel))


def server_api_url(settings) -> str | None:
    """Where the backend calls LiveKit's server API: MEDX_LIVEKIT_INTERNAL_URL, else MEDX_LIVEKIT_URL."""
    return settings.livekit_internal_url or settings.livekit_url


def make_livekit(settings) -> LiveKitServer | None:
    if settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret:
        return LiveKitServer(server_api_url(settings), settings.livekit_api_key, settings.livekit_api_secret)
    return None
