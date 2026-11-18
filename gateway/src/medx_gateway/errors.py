"""Gateway errors. Each carries the call-log ids written before it was raised, so a failed
NodeRun can still store them in `gateway_call_ids`.

`code` is a short, safe error code (it goes into the call log and may be shown to staff).
`transient` tells the Executor whether one more attempt could help (timeouts, HTTP 408 / 429 / 5xx,
connection errors, file storage unavailable); refusals, unsupported requests, configuration errors
and invalid replies are terminal.
"""

from __future__ import annotations


class GatewayError(Exception):
    """`str(error)` is safe to log (no prompt or reply content). `detail` may quote provider or model
    text; it is for in-process debugging only and never goes into the call log."""

    code: str = "gateway_error"
    transient: bool = False

    def __init__(self, message: str, call_ids: list[str] | None = None, *, detail: str | None = None,
                 code: str | None = None, transient: bool | None = None) -> None:
        super().__init__(message)
        self.call_ids: list[str] = list(call_ids or [])
        self.detail = detail or message
        if code is not None:
            self.code = code
        if transient is not None:
            self.transient = transient


class PolicyError(GatewayError):
    """Refused by the data-policy guard (R72). Nothing was sent."""

    code = "policy_refused"


class RevisionMismatchError(GatewayError):
    """The ProviderRef pins a model version the registry does not serve. Nothing was sent."""

    code = "revision_mismatch"


class UnsupportedError(GatewayError):
    """The Provider cannot do this (task, input type or modality, e.g. 3D volumes). Nothing was sent."""

    code = "unsupported"


class InputRefusedError(GatewayError):
    """An input failed the Gateway's checks (e.g. an image too large, wrong format or wrong hash). Nothing was sent."""

    code = "input_refused"


class UnknownProviderError(GatewayError):
    """No Provider is registered under that name. Recorded as a blocked attempt; nothing was sent."""

    code = "unknown_provider"


class FileUnavailableError(GatewayError):
    """The file store could not be reached (FileResolver raised `FileStorageUnavailable`). Nothing was sent."""

    code = "file_unavailable"
    transient = True


class GatewayTimeout(GatewayError):
    """The Provider did not answer within the timeout."""

    code = "timeout"
    transient = True


class ProviderCallError(GatewayError):
    """HTTP or connection error from the Provider, or a rules handler that raised."""

    code = "provider_error"


class InvalidOutputError(GatewayError):
    """The reply still failed validation after the repair attempt, or the validator itself failed."""

    code = "invalid_output"


class MalformedResponseError(GatewayError):
    """HTTP 200, but the body has no choices, a null message or is not JSON."""

    code = "malformed_response"


class CallLogError(GatewayError):
    """The call sink failed. If `start()` failed, nothing was sent."""

    code = "call_log_failed"
