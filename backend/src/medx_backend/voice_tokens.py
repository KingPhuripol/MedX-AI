"""Join tokens for voice sessions (DESIGN.md C7, S1-R33).

The browser gets a short-lived token for one room and nothing else; the LiveKit API key and
secret stay on the server. `app.state.token_minter` holds the minter (set in main.create_app),
so tests can swap it, the same way as `app.state.compile_trigger`.

- `LiveKitMinter` signs a LiveKit access token (a JWT, HS256) with PyJWT. Used when
  MEDX_LIVEKIT_URL, MEDX_LIVEKIT_API_KEY and MEDX_LIVEKIT_API_SECRET are all set.
- `DevMinter` returns an obviously fake token, for working without LiveKit. config.py refuses to
  start outside dev without the LiveKit settings, so it never runs there.

Two kinds of grant (api/voice.py picks): the session creator's token, with the fixed identity
`speaker-<session_id>`, may publish its microphone only (`canPublishSources: ["microphone"]`, no camera
or screen) and data (typed answers); every other staff reader gets a subscribe-only observer token with
its own identity.

`local_only_allowed` says whether a local_only session may get a token from this minter: true for the
dev minter (nothing leaves the backend), and for LiveKit only when both its URLs are on
MEDX_VOICE_LOCAL_ONLY_ALLOWLIST (`livekit_api.local_only_allowed`). It defaults to False.
"""

from datetime import datetime
from typing import Protocol

import jwt

from .config import Settings
from .livekit_api import local_only_allowed

DEV_SERVER_URL = "ws://localhost:7880"


class TokenMinter(Protocol):
    server_url: str
    """Where the browser connects, e.g. wss://medx.livekit.cloud."""
    local_only_allowed: bool
    """Whether a local_only session may use this LiveKit (both its URLs on MEDX_VOICE_LOCAL_ONLY_ALLOWLIST)."""

    def mint(self, *, room: str, identity: str, now: datetime, expires_at: datetime, publish: bool) -> str:
        """A token that lets `identity` join `room` from `now` until `expires_at`; with `publish`, also
        send audio and data, else only listen."""
        ...


class LiveKitMinter:
    def __init__(self, server_url: str, api_key: str, api_secret: str, *, local_only_allowed: bool = False):
        self.server_url = server_url
        self.local_only_allowed = local_only_allowed
        self._api_key = api_key
        self._api_secret = api_secret

    def mint(self, *, room: str, identity: str, now: datetime, expires_at: datetime, publish: bool) -> str:
        claims = {
            "iss": self._api_key,
            "sub": identity,
            "nbf": int(now.timestamp()),
            "exp": int(expires_at.timestamp()),
            "video": {"roomJoin": True, "room": room, "canSubscribe": True, "canPublish": publish,
                      "canPublishData": publish},
        }
        if publish:
            claims["video"]["canPublishSources"] = ["microphone"]  # the patient's microphone, nothing else
        return jwt.encode(claims, self._api_secret, algorithm="HS256")


class DevMinter:
    server_url = DEV_SERVER_URL
    local_only_allowed = True  # fake tokens: no LiveKit, nothing leaves the backend

    def mint(self, *, room: str, identity: str, now: datetime, expires_at: datetime, publish: bool) -> str:
        return f"dev-fake-token.{room}.{identity}.{'publish' if publish else 'subscribe'}"


def make_minter(settings: Settings) -> TokenMinter:
    if settings.livekit_url and settings.livekit_api_key and settings.livekit_api_secret:
        return LiveKitMinter(settings.livekit_url, settings.livekit_api_key, settings.livekit_api_secret,
                             local_only_allowed=local_only_allowed(settings))
    if settings.environment != "dev":  # config.py already refuses this; keep the guard next to the fake tokens
        raise ValueError("the dev voice token minter is only for MEDX_ENVIRONMENT=dev")
    return DevMinter()
