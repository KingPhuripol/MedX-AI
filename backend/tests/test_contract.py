"""The backend serves the contract's API (medx_contracts.api.build_app), and settings guard secrets."""

import json
import re

import pytest
from medx_contracts.api import build_app

from medx_backend.config import Settings
from medx_backend.main import create_app


def operations(schema: dict) -> set[tuple[str, str, str]]:
    """(path, method, success status) for every operation."""
    ops = set()
    for path, methods in schema["paths"].items():
        for method, op in methods.items():
            ok = min(code for code in op["responses"] if code.startswith("2"))
            ops.add((path, method, ok))
    return ops


def test_routes_match_the_contract():
    ours = {op for op in operations(create_app(Settings()).openapi()) if not op[0].startswith("/health")}
    assert ours == operations(build_app().openapi())


def test_every_schema_reference_resolves():
    """/events refers to the contract Event; it must be in components, or generators fail."""
    schema = create_app(Settings()).openapi()
    refs = set(re.findall(r'"\$ref": "#/components/schemas/([^"]+)"', json.dumps(schema)))
    assert "Event" in refs
    assert refs <= set(schema["components"]["schemas"])


LIVEKIT = {"livekit_url": "wss://lk.example.test", "livekit_api_key": "key", "livekit_api_secret": "s" * 32}


def test_dev_jwt_secret_is_refused_outside_dev():
    with pytest.raises(ValueError, match="MEDX_JWT_SECRET"):
        Settings(environment="production", **LIVEKIT)
    Settings(environment="production", jwt_secret="x" * 32, **LIVEKIT)
    with pytest.raises(ValueError, match="at least 32"):
        Settings(jwt_secret="short")
