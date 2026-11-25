import asyncio

import httpx
import pytest
from medx_contracts.nodes import ProviderKind
from medx_gateway.registry import ProviderConfig

from medx_backend.check_connectivity import check_provider


@pytest.mark.parametrize(("kind", "code", "body", "method", "expected"), [
    (ProviderKind.OWN_MODEL, 200, {"data": [{"id": "selected"}]}, "GET", "ok"),
    (ProviderKind.OWN_MODEL, 200, {"data": []}, "GET", "model_missing"),
    (ProviderKind.OWN_MODEL, 403, {}, "GET", "http_403"),
    (ProviderKind.SPECIALIST_MODEL, 405, {}, "OPTIONS", "http_reachable"),
])
def test_dependency_probe(kind, code, body, method, expected):
    provider = ProviderConfig(name="probe", kind=kind, revision="r1", model="selected",
                              base_url="http://example.test/v1", api_key="test")

    def handle(request):
        assert request.method == method and request.content == b""
        assert request.url.path == ("/v1/models" if method == "GET" else "/v1")
        assert request.headers["Authorization"] == "Bearer test"
        return httpx.Response(code, json=body)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            return await check_provider(client, provider)

    assert asyncio.run(run()) == expected
