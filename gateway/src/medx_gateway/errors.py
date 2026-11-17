"""Gateway errors. Each carries the call-log ids written before it was raised, so a failed
NodeRun can still store them in `gateway_call_ids`."""

from __future__ import annotations


class GatewayError(Exception):
    """`str(error)` is safe to log (no prompt or reply content). `detail` may quote provider or model
    text; it is for in-process debugging and is written to the call log only with log_prompts on."""

    def __init__(self, message: str, call_ids: list[str] | None = None, *, detail: str | None = None) -> None:
        super().__init__(message)
        self.call_ids: list[str] = list(call_ids or [])
        self.detail = detail or message


class PolicyError(GatewayError):
    """Refused by the data-policy guard (R72). Nothing was sent."""


class GatewayTimeout(GatewayError):
    """The Provider did not answer within the timeout."""


class ProviderCallError(GatewayError):
    """HTTP or connection error from the Provider."""


class InvalidOutputError(GatewayError):
    """The reply still failed schema validation after the retry, or the validator itself failed."""


class MalformedResponseError(GatewayError):
    """HTTP 200, but the body has no choices or a null message."""
