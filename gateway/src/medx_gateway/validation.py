"""Reply validation results that are safe to log."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError


@dataclass(frozen=True)
class Problem:
    """Why a reply is invalid, in two forms plus a code.

    `detail` may quote the reply (rejected values, model text). It is shown to the model on the repair
    attempt and kept in-process, never written to the call log. `summary` is safe to log: error types and
    locations, never values. `code` is the call log's error_code.
    """

    detail: str
    summary: str
    code: str = "invalid_output"

    @classmethod
    def from_validation_error(cls, e: ValidationError, known_names: frozenset[str] = frozenset()) -> Problem:
        """Summary keeps pydantic error types, list indexes and location parts in `known_names`
        (e.g. schema_names(schema)). Anything else, such as a model-invented key, becomes `<extra>`."""
        parts = []
        for err in e.errors():
            loc = ".".join(_safe_loc_part(x, known_names) for x in err.get("loc", ())) or "<root>"
            parts.append(f"{err['type']}@{loc}")
        return cls(detail=str(e), summary="validation: " + "; ".join(parts), code="validation")


def _safe_loc_part(part: Any, known_names: frozenset[str]) -> str:
    if isinstance(part, int):
        return str(part)
    return part if isinstance(part, str) and part in known_names else "<extra>"


def schema_names(schema: Any) -> frozenset[str]:
    """Every name a JSON Schema defines: property names, $defs names, titles and string const / enum values
    (union tags). These are the location parts that can't carry model text."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("properties", "$defs"):
                if isinstance(node.get(key), dict):
                    names.update(node[key])
            for key in ("title", "const"):
                if isinstance(node.get(key), str):
                    names.add(node[key])
            names.update(v for v in node.get("enum", []) if isinstance(v, str))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(schema)
    return frozenset(names)


Validator = Callable[[str], tuple[Any, "Problem | str | None"]]
"""raw reply -> (parsed, None) or (None, problem). A plain-string problem is logged only as 'invalid output'."""


def as_problem(p: Problem | str | None) -> Problem | None:
    if p is None or isinstance(p, Problem):
        return p
    return Problem(detail=p, summary="invalid output")
