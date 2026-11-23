"""MedRec TH's local TMT–FEST pair screening over read-only reference indexes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import combinations
from itertools import product as cartesian_product

from medx_contracts.medication_screening import (
    MAX_SCREEN_ROWS,
    FestClassificationSupport,
    FestIngredientMatch,
    FestInteraction,
    FestScreeningReport,
    FestScreeningRow,
    ScreenedMedicationPair,
)

from .ddinter import DDInterIndex
from .ingredient_routes import RULE_SUMMARIES, IngredientATC, IngredientRoutes
from .tmt import Catalogue

# Controlled patient route values, from MedRec TH's FEST 7477 crosswalk.
FEST_ROUTES = {
    "oral": "53", "by mouth": "53", "ophthalmic": "52", "ocular": "52", "otic": "6",
    "nasal": "51", "intranasal": "51", "transdermal": "65", "sublingual": "63",
    "vaginal": "67", "rectal": "59", "intraperitoneal": "37", "inhalation": "11",
}
NO_ACTION = "Ingen tiltak nødvendig"
ATC = re.compile(r"[A-Z][0-9]{2}[A-Z]{2}[0-9]{2}")
RuleSides = dict[str, dict[int, set[str]]]


@dataclass(frozen=True)
class ProductMapping:
    composition_status: str
    ddi_status: str
    form: str | None
    route: str | None
    ingredients: dict[str, str]
    atcs: frozenset[str]


@dataclass(frozen=True)
class FestIndex:
    release: str
    sha256: str
    mapping_version: str
    mapping_sha256: str
    fingerprint: str
    products: dict[str, ProductMapping]
    rules: dict[str, FestInteraction]
    memberships: dict[str, list[tuple[str, int]]]
    unassessed: frozenset[str]
    routes: IngredientRoutes

    def _membership(self, row: FestScreeningRow, catalogue: Catalogue) -> Membership:
        selected = catalogue.selected(row.medication)
        if selected is None:
            return Membership(gaps=["Select and corroborate a product from the current TMT release."])
        mapped = self.products.get(selected.tpu)
        if mapped is None:
            return Membership(gaps=["The selected product has no current TMT–FEST mapping row."])
        composition = mapped.ingredients if mapped.composition_status == "complete" else {}
        member = Membership(ingredients=composition)
        atcs = mapped.atcs
        if mapped.ddi_status != "mapped" or not atcs:
            member.gaps.append("Exact TMT–FEST mapping unavailable (" + mapped.ddi_status.replace("_", " ") + ").")
            if mapped.form and mapped.route:
                member.ingredient_atc = self.routes.resolve(
                    ingredients=composition, form_route=(mapped.form, mapped.route),
                    composition_status=mapped.composition_status, ddi_status=mapped.ddi_status,
                )
            if member.ingredient_atc is None:
                return member
            atcs = frozenset(member.ingredient_atc.atcs)
            member.gaps[0] = "Oral ingredient ATCs were checked. Exact product coverage remains incomplete."
            if len(atcs) > 1:
                member.alternatives = {code: {} for code in sorted(atcs)}
        route = row.medication.route
        if route is None:
            member.notes.append("Actual route was not provided. The lookup uses the selected formulation.")
        elif mapped.route is None or FEST_ROUTES.get(route.strip().casefold()) != mapped.route:
            member.gaps.append("Documented route does not match the catalogue route or cannot be checked.")
        for atc in sorted(atcs):
            if not ATC.fullmatch(atc):
                member.gaps.append(f"{atc} is not a supported full ATC code.")
                continue
            # A full-code unassessed mark describes coverage. It never erases a positive source rule.
            if atc in self.unassessed:
                member.gaps.append(f"FEST explicitly marks {atc} as unassessed.")
            for length in (1, 3, 4, 5, 7):
                code = atc[:length]
                for rule_id, side in self.memberships.get(code, ()):
                    member.sides.setdefault(rule_id, {}).setdefault(side, set()).add(code)
                    if member.alternatives:
                        member.alternatives[atc].setdefault(rule_id, {}).setdefault(side, set()).add(code)
        return member

    def _pair(self, left: Membership, right: Membership) -> tuple[str, list[str], list[FestInteraction]]:
        sides = (("First row", left), ("Second row", right))
        reasons = [f"{label}: {gap}" for label, member in sides for gap in member.gaps]
        matches = _opposing_matches(left.sides, right.sides)
        references = {(ref.title, ref.url): ref for member in (left, right) if member.ingredient_atc
                      for ref in member.ingredient_atc.references}
        uses_fallback = left.ingredient_atc is not None or right.ingredient_atc is not None
        if uses_fallback:
            matches = {key: match for key, match in matches.items() if self.rules[key].relevance != NO_ACTION}
        support = _classification_support(left, right, set(matches))
        if support and any(len(value.matches) < value.total for value in support.values()):
            reasons.append("A matched rule applies to only some supported classifications. Confirm the product indication.")
        interactions = []
        for key, atcs in matches.items():
            basis = None
            if uses_fallback:
                english, thai = RULE_SUMMARIES.get(key, (None, None))
                basis = FestIngredientMatch(mapping_version=self.routes.version, references=list(references.values()),
                                            classification_support=support.get(key), summary_en=english, summary_th=thai)
            interactions.append(self.rules[key].model_copy(update={"matched_atcs": atcs, "ingredient_route_match": basis}))
        if left.gaps or right.gaps:
            status = "partial" if interactions else "unassessed"
        else:
            status = "potential" if any(rule.relevance != NO_ACTION for rule in interactions) else "lookup_complete"
        if any(rule.condition for rule in interactions):
            reasons.append("A matched FEST rule has a situation criterion. Review it with the original source.")
        if interactions:
            reasons.append("Review the conditions and actual overlapping exposure before interpreting the findings.")
        elif not reasons:
            reasons.append("No opposing-group rule matched the indexed ATCs in this release. Coverage is limited.")
        reasons.extend(f"{label}: {note}" for label, member in sides for note in member.notes)
        return status, reasons, interactions


@dataclass
class Membership:
    ingredients: dict[str, str] = field(default_factory=dict)
    sides: RuleSides = field(default_factory=dict)
    alternatives: dict[str, RuleSides] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    ingredient_atc: IngredientATC | None = None


def _opposing_matches(left: RuleSides, right: RuleSides) -> dict[str, tuple[list[str], list[str]]]:
    matches = {}
    for key in sorted(left.keys() & right.keys()):
        matched_left, matched_right = set(), set()
        for side in (1, 2):
            left_codes = left[key].get(side, set())
            right_codes = right[key].get(3 - side, set())
            if left_codes and right_codes:
                matched_left.update(left_codes)
                matched_right.update(right_codes)
        if matched_left:
            matches[key] = sorted(matched_left), sorted(matched_right)
    return matches


def _classification_support(left: Membership, right: Membership, matched: set[str]) -> dict[str, FestClassificationSupport]:
    if not matched or not (left.alternatives or right.alternatives):
        return {}
    alternatives_left = left.alternatives or {None: left.sides}
    alternatives_right = right.alternatives or {None: right.sides}
    total = len(alternatives_left) * len(alternatives_right)
    support = {rule: FestClassificationSupport(total=total, matches=[]) for rule in matched}
    for (code_a, sides_a), (code_b, sides_b) in cartesian_product(alternatives_left.items(), alternatives_right.items()):
        for rule in matched & _opposing_matches(sides_a, sides_b).keys():
            support[rule].matches.append((code_a, code_b))
    return support


def screen_medications(catalogue: Catalogue, rows: list[FestScreeningRow],
                       index: FestIndex | None, ddinter: DDInterIndex | None = None, *,
                       home_row_ids: set[str] | frozenset[str] = frozenset()) -> FestScreeningReport:
    order_count = sum(row.row_id not in home_row_ids for row in rows)
    if max(order_count, len(rows) - order_count) > MAX_SCREEN_ROWS:
        return FestScreeningReport(
            tmt_release=catalogue.release, fest_release=index.release if index else None,
            fest_sha256=index.sha256 if index else None, mapping_version=index.mapping_version if index else None,
            mapping_sha256=index.mapping_sha256 if index else None, ingredient_mapping_version=None,
            ddinter_release=ddinter.release if ddinter else None, ddinter_sha256=ddinter.sha256 if ddinter else None,
            rows=[], pairs=[], unavailable_reason=(
                f"Screen at most {MAX_SCREEN_ROWS} ordered and {MAX_SCREEN_ROWS} home medicines at once."
                if home_row_ids else f"Select at most {MAX_SCREEN_ROWS} medications to screen."
            ),
        )
    if index is None:
        members = [Membership(ingredients=dict(catalogue.resolve(row.medication).substances)) for row in rows]
    else:
        members = [index._membership(row, catalogue) for row in rows]
    ddinter_rows = {row.row_id: ddinter.coverage(catalogue.selected(row.medication)) for row in rows} if ddinter else {}
    pairs = []
    for (a, left), (b, right) in combinations(zip(rows, members, strict=True), 2):
        if a.row_id in home_row_ids and b.row_id in home_row_ids:
            continue
        status, reasons, interactions = (
            index._pair(left, right) if index else ("unassessed", ["Local FEST references are unavailable."], [])
        )
        shared = {code: left.ingredients[code] for code in sorted(left.ingredients.keys() & right.ingredients.keys())}
        duplicate = "potential" if shared else "lookup_complete" if left.ingredients and right.ingredients else "unassessed"
        fest_status = status
        secondary = None
        if ddinter:
            secondary = ddinter.screen(ddinter_rows[a.row_id], ddinter_rows[b.row_id])
            statuses = {fest_status, secondary.status}
            if statuses == {"unassessed"}:
                status = "unassessed"
            elif statuses & {"partial", "unassessed"}:
                status = "partial"
            elif "potential" in statuses:
                status = "potential"
            else:
                status = "lookup_complete"
        pairs.append(ScreenedMedicationPair(
            fest_status=fest_status if ddinter else None, ddinter=secondary,
            row_ids=(a.row_id, b.row_id), status=status, reasons=reasons, interactions=interactions,
            shared_substances=shared, duplicate_status=duplicate,
        ))
    return FestScreeningReport(
        tmt_release=catalogue.release, fest_release=index.release if index else None,
        fest_sha256=index.sha256 if index else None, mapping_version=index.mapping_version if index else None,
        mapping_sha256=index.mapping_sha256 if index else None,
        ingredient_mapping_version=index.routes.version if index and any(row.ingredient_atc for row in members) else None,
        ddinter_release=ddinter.release if ddinter else None, ddinter_sha256=ddinter.sha256 if ddinter else None,
        rows=rows, pairs=pairs,
        unavailable_reason=None if index or ddinter else "Local FEST references are unavailable.",
    )
