"""Paxa Labs API client (STT and TTS). Synthetic `external_allowed` sessions only.

Every request checks the session's data policy first, so a `local_only` session can't reach Paxa even if
a caller builds the client by mistake: construction refuses too. The key comes from `PAXA_API_KEY` in the
environment, is kept as a `SecretStr`, goes only into the `Authorization` header and never into a log,
an exception message or a repr. Redirects are not followed and environment proxies are not used, so the
key can't be sent to another host. The base URL must be https on a fixed host allowlist (`api.paxalabs.com`
by default); it is checked when the client is built, before any request carries the key.
"""

from __future__ import annotations

import io
import wave
from collections.abc import AsyncIterator

import httpx
from medx_contracts.common import DataPolicy
from pydantic import SecretStr

from .policy import require_external

DEFAULT_BASE_URL = "https://api.paxalabs.com"
DEFAULT_HOSTS: tuple[str, ...] = ("api.paxalabs.com",)


class PaxaError(RuntimeError):
    """A Paxa call failed. The message holds the HTTP status or error type only."""


class PaxaUrlRefused(ValueError):
    """The Paxa base URL is not https on an allowed host."""


def check_base_url(base_url: str, allowed_hosts: tuple[str, ...] | list[str] = DEFAULT_HOSTS) -> str:
    """The base URL without a trailing slash, if it is https, on an allowed host, on port 443, with no user
    info, query or fragment. Raises PaxaUrlRefused otherwise (the message never holds the URL's user info)."""
    try:
        url = httpx.URL(base_url)
    except (httpx.InvalidURL, TypeError):
        raise PaxaUrlRefused("Paxa base URL is not a URL") from None
    if url.scheme != "https":
        raise PaxaUrlRefused("Paxa base URL must be https")
    if url.userinfo or url.query or url.fragment:
        raise PaxaUrlRefused("Paxa base URL must not carry user info, a query or a fragment")
    if url.port not in (None, 443):
        raise PaxaUrlRefused("Paxa base URL must use the default https port")
    hosts = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if url.host.lower() not in hosts:
        raise PaxaUrlRefused("Paxa base URL host is not on MEDX_VOICE_PAXA_ALLOWED_HOSTS")
    if url.path not in ("", "/"):
        raise PaxaUrlRefused("Paxa base URL must not have a path")
    return f"https://{url.host}"


def pcm_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    """16-bit little-endian PCM in a RIFF/WAV container."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return out.getvalue()


class PaxaClient:
    def __init__(self, api_key: SecretStr, policy: DataPolicy, *, base_url: str = DEFAULT_BASE_URL,
                 allowed_hosts: tuple[str, ...] | list[str] = DEFAULT_HOSTS,
                 http: httpx.AsyncClient | None = None, timeout_s: float = 30.0) -> None:
        require_external(policy, "Paxa")
        if not api_key.get_secret_value():
            raise ValueError("PAXA_API_KEY is empty")
        self._hosts = tuple(allowed_hosts)
        self._base = check_base_url(base_url, self._hosts)
        if http is not None and http.follow_redirects:
            raise ValueError("the Paxa HTTP client must not follow redirects")
        self._key = api_key
        self._policy = policy
        self._own_http = http is None
        # No redirects and no environment proxies: the bearer goes to the checked host only.
        self._http = http or httpx.AsyncClient(timeout=timeout_s, follow_redirects=False, trust_env=False)

    def __repr__(self) -> str:
        return f"PaxaClient(base_url={self._base!r}, policy={self._policy})"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key.get_secret_value()}"}

    def _check(self, service: str) -> None:
        require_external(self._policy, service)
        check_base_url(self._base, self._hosts)

    async def transcribe(self, pcm: bytes, *, sample_rate: int, model: str, language: str) -> str:
        """One finished utterance (16-bit mono PCM) -> text. `POST /v1/stt`, multipart."""
        self._check("Paxa STT")
        files = {"audio": ("utterance.wav", pcm_to_wav(pcm, sample_rate), "audio/wav")}
        data = {"model": model, "language": language}
        try:
            r = await self._http.post(f"{self._base}/v1/stt", headers=self._headers(), files=files, data=data,
                                      follow_redirects=False)
        except httpx.HTTPError as e:
            raise PaxaError(f"Paxa STT request failed: {type(e).__name__}") from None
        if r.status_code != 200:
            raise PaxaError(f"Paxa STT answered HTTP {r.status_code}")
        try:
            text = r.json()["text"]
        except (ValueError, KeyError, TypeError):
            raise PaxaError("Paxa STT reply has no text") from None
        if not isinstance(text, str):
            raise PaxaError("Paxa STT reply text is not a string")
        return text

    async def tts_stream(self, text: str, *, voice: str, model: str) -> AsyncIterator[bytes]:
        """`POST /v1/tts` with `stream: true`. Yields the MP3 bytes as they arrive."""
        self._check("Paxa TTS")
        body = {"text": text, "voice": voice, "model": model, "stream": True}
        try:
            async with self._http.stream("POST", f"{self._base}/v1/tts", headers=self._headers(), json=body,
                                         follow_redirects=False) as r:
                if r.status_code != 200:
                    raise PaxaError(f"Paxa TTS answered HTTP {r.status_code}")
                async for chunk in r.aiter_bytes():
                    if chunk:
                        yield chunk
        except httpx.HTTPError as e:
            raise PaxaError(f"Paxa TTS request failed: {type(e).__name__}") from None

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()
