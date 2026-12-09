"""Exact local TMT ingredient lookup against a versioned DDInter 2.0 pair export."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import product

from medx_contracts.medication_screening import DDInterInteraction, DDInterPair

from .tmt import Product, name_key

_SALT_WORDS = frozenset([
    "sodium", "potassium", "calcium", "magnesium", "hydrochloride", "hcl", "hydrobromide", "sulfate", "sulphate",
    "phosphate", "acetate", "maleate", "mesylate", "besylate", "tartrate", "citrate", "fumarate", "succinate",
    "bromide", "chloride", "monohydrate", "dihydrate", "trihydrate", "anhydrous",
])


def _without_salt(key: str) -> list[str]:
    """The name with trailing salt words removed one at a time, longest first: "a sodium monohydrate" ->
    ["a sodium", "a"], so a more specific indexed name wins over the bare base."""
    words, shorter = key.split(), []
    while len(words) > 1 and words[-1] in _SALT_WORDS:
        words.pop()
        shorter.append(" ".join(words))
    return shorter


@dataclass
class IngredientCoverage:
    ids: set[str]
    unmapped: list[str]
    gap: str | None = None


class DDInterIndex:
    def __init__(self, raw: bytes) -> None:
        data = json.loads(raw)
        if data["schema"] != 1 or not data["release"] or not data["source_sha256"]:
            raise ValueError("Unsupported DDInter index or missing provenance")
        self.release = data["release"]
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.drugs: dict[str, str] = data["drugs"]
        self.by_name: dict[str, set[str]] = defaultdict(set)
        for drug_id, name in self.drugs.items():
            self.by_name[name_key(name)].add(drug_id)
        self.pairs: dict[tuple[str, str], str] = {}
        for a, b, level in data["pairs"]:
            if a not in self.drugs or b not in self.drugs or not level or (a, b) in self.pairs or a > b:
                raise ValueError("Invalid DDInter pair index")
            self.pairs[a, b] = level
        if not self.pairs:
            raise ValueError("Empty DDInter pair index")

    def coverage(self, selected: Product | None) -> IngredientCoverage:
        if selected is None or selected.coverage != "complete":
            return IngredientCoverage(set(), [], "A corroborated TMT product with complete composition is required.")
        covered = set()
        unmapped = []
        for _, name in selected.substances:
            key = name_key(name)
            ids = self.by_name.get(key, set())
            if not ids:  # only retry with the salt stripped when the exact name matched nothing
                ids = next((found for k in _without_salt(key) if (found := self.by_name.get(k))), set())
            if len(ids) == 1:
                covered.update(ids)
            else:
                unmapped.append(name)
        return IngredientCoverage(covered, unmapped)

    def screen(self, left: IngredientCoverage, right: IngredientCoverage) -> DDInterPair:
        reasons = [f"{side}: {item.gap}" for side, item in (("First row", left), ("Second row", right)) if item.gap]
        if left.unmapped or right.unmapped:
            reasons.append("Some TMT ingredients have no unique exact name in the indexed DDInter export.")
        interactions = []
        checked = set()
        for a, b in product(sorted(left.ids), sorted(right.ids)):
            key = tuple(sorted((a, b)))
            if key in checked or a == b:
                continue
            checked.add(key)
            if level := self.pairs.get(key):
                interactions.append(DDInterInteraction(drug_ids=(a, b), drug_names=(self.drugs[a], self.drugs[b]),
                                                      severity=level))
        if reasons or not checked:
            status = "partial" if checked else "unassessed"
            if not checked:
                reasons.append("No distinct mapped ingredient pair was available for lookup.")
        else:
            status = "potential" if interactions else "lookup_complete"
        if checked and not interactions:
            reasons.append("No interaction was listed for the checked ingredient pairs in this export.")
        return DDInterPair(status=status, interactions=interactions, reasons=reasons,
                           unmapped_substances=(left.unmapped, right.unmapped))
