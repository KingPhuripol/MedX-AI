"""Demo: run the T1 department suggestion on the synthetic demo patient through every own-model Provider.

    uv run python -m medx_gateway.demo

Prints each validated result with its call-log record id, latency and tokens. No secrets are printed.
"""

from __future__ import annotations

import asyncio
import json
import sys

from medx_contracts.nodes import ProviderKind

from .config import GatewaySettings
from .errors import GatewayError
from .gateway import Gateway
from .tasks import NodeResult, run_t1_department


def _print_result(name: str, model: str | None, r: NodeResult | BaseException) -> None:
    print(f"== {name} ({model})")
    if isinstance(r, GatewayError):
        print(f"   FAILED: {type(r).__name__}: {r}")
        print(f"   call ids: {r.call_ids}  code: {r.code}")
        return
    if isinstance(r, BaseException):
        print(f"   FAILED: {type(r).__name__}: {r}")
        return
    if r.abstained_by_rule:
        print("   abstained by rule (model not called)")
    else:
        print(f"   response: {json.dumps(r.response.model_dump(mode='json'), ensure_ascii=False)}")
    for o in r.outputs:
        print(f"   output {o.output_id} ({o.output_type.value}, {o.data_policy.value}) cites={o.cites}")
    print(f"   check_output problems: {r.problems or 'none'}")
    u = r.usage
    print(f"   call ids: {r.call_ids}  attempts: {len(r.call_ids)}  latency: {r.latency_ms:.0f} ms  "
          f"tokens: prompt={u.prompt_tokens} completion={u.completion_tokens} total={u.total_tokens}")


async def main() -> int:
    settings = GatewaySettings()
    gateway = Gateway.from_settings(settings)
    names = [n for n in gateway.registry.names() if gateway.registry.get(n).kind is ProviderKind.OWN_MODEL]
    if not names:
        print("No own-model Provider configured. Set the variables your providers file names, incl. the revision "
              "(default file: MEDX_GATEWAY_QWEN_* / MEDX_GATEWAY_GEMMA_*; see README, 'Providers').")
        return 1
    print(f"T1 department suggestion, demo patient p-demo-001 (synthetic). Call log: {settings.call_log_path}\n")
    try:
        results = await asyncio.gather(*(run_t1_department(gateway, n) for n in names), return_exceptions=True)
    finally:
        await gateway.aclose()
    for name, r in zip(names, results, strict=True):
        _print_result(name, gateway.registry.get(name).model, r)
        print()
    return 0 if all(not isinstance(r, BaseException) for r in results) else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
