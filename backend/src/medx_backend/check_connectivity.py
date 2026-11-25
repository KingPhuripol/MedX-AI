"""On-demand dependency checks. Run inside the backend container with python -m medx_backend.check_connectivity."""

import asyncio
import json

import httpx
from medx_gateway.config import GatewaySettings
from medx_gateway.registry import AdapterKind, ProviderConfig, build_registry

from .config import Settings
from .livekit_api import LiveKitError, make_livekit


async def check_provider(client: httpx.AsyncClient, cfg: ProviderConfig) -> str:
    headers = dict(cfg.headers)
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key.get_secret_value()}"
    try:
        if cfg.adapter == AdapterKind.SPECIALIST:
            # There is no shared specialist health contract. OPTIONS checks transport without sending a case.
            response = await client.options(cfg.base_url, headers=headers)
            if response.is_success or response.status_code == 405:
                return "http_reachable"
        else:
            response = await client.get(cfg.base_url.rstrip("/") + "/models", headers=headers)
            if response.is_success:
                data = response.json()["data"]
                if not isinstance(data, list):
                    return "invalid_model_list"
                return "ok" if any(isinstance(m, dict) and m.get("id") == cfg.model for m in data) else "model_missing"
        return f"http_{response.status_code}"
    except httpx.HTTPError as exc:
        return type(exc).__name__
    except (ValueError, KeyError, TypeError):
        return "invalid_model_list"


async def run() -> int:
    settings = Settings()
    livekit = make_livekit(settings)
    results = {}
    if livekit:
        try:
            await livekit.list_rooms(names=["medx-connectivity-check"])
            results["livekit"] = "ok"
        except LiveKitError as exc:
            results["livekit"] = exc.code
        finally:
            await livekit.aclose()
    else:
        results["livekit"] = "unconfigured"
    try:
        registry = build_registry(GatewaySettings())
    except (OSError, ValueError):
        results["providers"] = "invalid_configuration"
    else:
        async with httpx.AsyncClient(timeout=settings.dependency_timeout, trust_env=False) as client:
            results["providers"] = {name: await check_provider(client, registry.get(name)) for name in registry.names()}
    print(json.dumps(results, sort_keys=True))
    providers = results["providers"]
    return int(results["livekit"] != "ok" or not isinstance(providers, dict) or not providers
               or any(v not in ("ok", "http_reachable") for v in providers.values()))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
