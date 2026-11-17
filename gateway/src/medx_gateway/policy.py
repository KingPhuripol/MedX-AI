"""Data-policy guard (Sem1 R72): local_only data never goes to an external Provider.

Runs before every model request. The rule itself lives in the contract
(`medx_contracts.model_io.gateway_refusal`); this module adds the fail-safe defaults.
"""

from __future__ import annotations

from medx_contracts.common import DataPolicy, most_restrictive
from medx_contracts.model_io import gateway_refusal
from medx_contracts.nodes import ProviderKind

from .errors import PolicyError

__all__ = ["PolicyError", "check_policy", "request_policy"]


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
