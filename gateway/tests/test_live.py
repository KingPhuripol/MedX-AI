"""Live smoke test against the team's vLLM endpoints. Skipped unless MEDX_GATEWAY_LIVE=1.

    MEDX_GATEWAY_LIVE=1 uv run pytest -q tests/test_live.py

Sends only "Say hello!" and the synthetic demo patient. Writes to the real call log.
"""

import asyncio
import os

import pytest
from medx_contracts.common import DataPolicy
from medx_contracts.nodes import ProviderKind

from medx_gateway.config import GatewaySettings
from medx_gateway.gateway import Gateway
from medx_gateway.tasks import run_t1_department

pytestmark = pytest.mark.skipif(os.environ.get("MEDX_GATEWAY_LIVE") != "1", reason="set MEDX_GATEWAY_LIVE=1")


def own_models(gw: Gateway) -> list[str]:
    return [n for n in gw.registry.names() if gw.registry.get(n).kind is ProviderKind.OWN_MODEL]


def test_live_hello_and_t1_department():
    async def run():
        gw = Gateway.from_settings(GatewaySettings())
        names = own_models(gw)
        assert names, "no own-model Provider configured"
        try:
            for name in names:
                hello = await gw.chat(name, [{"role": "user", "content": "Say hello!"}],
                                      data_policy=DataPolicy.EXTERNAL_ALLOWED, params={"max_tokens": 32})
                assert hello.text.strip(), name
                r = await run_t1_department(gw, name)
                assert r.problems == [], (name, r.problems)
                assert r.outputs and r.call_ids
        finally:
            await gw.aclose()

    asyncio.run(run())
