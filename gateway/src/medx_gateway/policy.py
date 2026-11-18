"""Data-policy guard (Sem1 R72): local_only data never leaves machines the team controls.

Runs before every model request. Two checks:
- `check_policy`: the contract's rule (`medx_contracts.model_io.gateway_refusal`) by Provider kind, plus the
  fail-safe defaults: local_only never goes to an external_model Provider.
- `check_destination`: Provider kind is not proof of where a request goes. A network Provider (own_model,
  specialist_model, external_model) gets local_only data only when its base URL is on the local-only
  allowlist (MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST). An empty list refuses all (fail closed). In-process rules
  Providers are exempt.
"""

from __future__ import annotations

from medx_contracts.common import DataPolicy, most_restrictive
from medx_contracts.model_io import gateway_refusal
from medx_contracts.nodes import ProviderKind

from .errors import PolicyError
from .registry import base_url_allowed

__all__ = ["PolicyError", "check_destination", "check_policy", "request_policy"]


def request_policy(inputs: list, declared: DataPolicy | None = None) -> DataPolicy:
    """The most restrictive policy of the inputs and of what the caller declared.

    Fail safe: an input without a policy, or a request with no inputs and no declared
    policy (free text whose origin we don't know), counts as local_only.
    """
    policies = [getattr(x, "data_policy", None) or DataPolicy.LOCAL_ONLY for x in inputs]
    if declared is not None:
        policies.append(declared)
    if not policies:
        return DataPolicy.LOCAL_ONLY
    return most_restrictive(policies)


def check_policy(provider_kind: ProviderKind, inputs: list, declared: DataPolicy | None = None) -> DataPolicy:
    """Return the request's policy, or raise PolicyError if this Provider may not receive it."""
    refusal = gateway_refusal(provider_kind, inputs)
    if refusal:
        raise PolicyError(refusal)
    policy = request_policy(inputs, declared)
    if provider_kind is ProviderKind.EXTERNAL_MODEL and policy is DataPolicy.LOCAL_ONLY:
        why = "declared local_only" if declared is DataPolicy.LOCAL_ONLY else "no data_policy given (fail safe)"
        raise PolicyError(f"refused: request is local_only ({why}) and cannot go to an external provider")
    return policy


def check_destination(provider_kind: ProviderKind, base_url: str | None, policy: DataPolicy,
                      local_only_allowlist: list[str] | tuple[str, ...]) -> None:
    """Raise PolicyError if local_only data would go to a network destination not on the local-only allowlist."""
    if policy is not DataPolicy.LOCAL_ONLY or provider_kind is ProviderKind.RULES:
        return
    if not base_url_allowed(base_url, local_only_allowlist):
        raise PolicyError("refused: request is local_only and the provider's base URL is not on the local-only "
                          "allowlist (MEDX_GATEWAY_LOCAL_ONLY_ALLOWLIST)", code="local_only_not_allowlisted")
