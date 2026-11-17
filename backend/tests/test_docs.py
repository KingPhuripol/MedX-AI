"""docs/api/ keeps up with the code: every endpoint is mapped, every Problem code is explained. Runs without Docker."""

import ast
from pathlib import Path

from medx_contracts.api import build_app

from medx_backend.main import create_app

from .test_routes_need_auth import DOWN, walk

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs" / "api"
SRC = ROOT / "backend" / "src" / "medx_backend"


def test_every_endpoint_is_in_the_mapping():
    mapping = (DOCS / "mapping.md").read_text()
    contract = {(m.upper(), p) for p, ops in build_app().openapi()["paths"].items() for m in ops}
    internal = {
        (m, path) for path, route in walk(create_app(DOWN).routes)
        if path.startswith("/internal/") for m in getattr(route, "methods", ())
    }
    assert internal, "found no internal routes"
    missing = sorted(f"{m} {p}" for m, p in contract | internal if f"`{m} {p}`" not in mapping)
    assert not missing, f"add these to docs/api/mapping.md: {missing}"


def _codes() -> set[str]:
    """Problem codes in the source: ApiError(status, detail, "code"), _problem(status, detail, "code"),
    and {"code": "..."} literals."""
    codes = set()
    for file in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("ApiError", "_problem"):
                if len(node.args) >= 3 and isinstance(node.args[2], ast.Constant) and node.args[2].value:
                    codes.add(node.args[2].value)
            elif isinstance(node, ast.Dict):
                for k, v in zip(node.keys, node.values, strict=True):
                    if isinstance(k, ast.Constant) and k.value == "code" and isinstance(v, ast.Constant) and v.value:
                        codes.add(v.value)
    return codes


def test_every_problem_code_is_in_the_guide():
    guide = (DOCS / "README.md").read_text()
    codes = _codes()
    assert {"not_found", "unauthorized", "validation_error", "internal_error"} <= codes, "the scan missed codes"
    missing = sorted(c for c in codes if f"`{c}`" not in guide)
    assert not missing, f"add these to the error table in docs/api/README.md: {missing}"
