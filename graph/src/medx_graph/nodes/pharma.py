"""Pharma Agent (T3) with the Rules Provider: deterministic medication reconciliation.

SYNTHETIC RULES, NOT CLINICALLY VALIDATED. The drug data is the small `pharma_rules synthetic-0.1`
dictionary in `pharma_rules.py`. Every issue is a suggestion the pharmacist reviews at the T3
checkpoint (AGENTS.md rule 4); this handler never decides anything.

It compares each line of the encounter's new-order lists (the triggering one and earlier ones, so a
duplicate split over two orders is found) with the other new-order lines, the prior and
patient-reported lists, and the medications and allergies in the intake Findings (Reader: Text).
Dispensed lists are context only (contract `MedicationListKind`) and are not compared. Rules, in order:

| rule_id | issue_type | When |
|---|---|---|
| `pharma.not_in_dictionary` | see ISSUE_TYPE_NOT_IN_DICTIONARY | an ordered drug is not in the dictionary, so no other rule could check it |
| `pharma.not_in_dictionary.compared` | see ISSUE_TYPE_NOT_IN_DICTIONARY | a drug on a list the orders are compared with is not in the dictionary |
| `pharma.identity_unclear` | see ISSUE_TYPE_NOT_IN_DICTIONARY | an order's name and generic name are different dictionary drugs, neither containing the other |
| `pharma.allergy_not_in_dictionary` | see ISSUE_TYPE_NOT_IN_DICTIONARY | a recorded allergy matches no dictionary drug, class or group, so no order was checked against it |
| `pharma.intake_missing` | see ISSUE_TYPE_NOT_IN_DICTIONARY | no intake Findings reached the node, so intake allergies and medications were not checked |
| `pharma.dose_not_compared` | see ISSUE_TYPE_NOT_IN_DICTIONARY | the same drug is on a compared list without a dose in mg, g or mcg |
| `pharma.dose_unchecked` | dose_mismatch | an ordered dose is missing or not in mg, g or mcg |
| `pharma.dose_out_of_range` | dose_mismatch | an ordered dose is outside the dictionary's per-dose range |
| `pharma.dose_differs_from_list` | dose_mismatch | the same drug is on a compared list with a different dose |
| `pharma.allergy_conflict` | allergy_conflict | an ordered drug's ingredient, class or allergy group matches a known allergy |
| `pharma.allergy_conflict.name` | allergy_conflict | an unknown ordered drug's name contains a known allergy term |
| `pharma.duplicate.same_ingredient` | duplicate_therapy | two different lines share an ingredient (or one drug is ordered twice) |
| `pharma.duplicate.same_class` | duplicate_therapy | two different drugs share a therapeutic class |

The same drug at the same dose on an order and a prior list is a continuation, not an issue.
Every issue lists in `conflicting_sources` the input ids it came from: MedicationList item ids
and, for intake medications and allergies, the Reader: Text Findings output id. Nothing is
silently passed: a drug the dictionary does not know is always reported.

The handler refuses (`unsupported`) a Provider whose name or version is not its own. RULES_VERSION
names both the rule logic (LOGIC_VERSION) and the dictionary, so a change to either is a new
CacheKey. Bump LOGIC_VERSION with any change to this file's rules.

No drug-drug interaction checks: DESIGN.md C10 keeps them out of scope (no licensed drug database).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from medx_contracts.common import MedicationEntry
from medx_contracts.data import MedicationList, MedicationListKind
from medx_contracts.graph import GraphNode
from medx_contracts.model_io import RunContext, inputs_policy
from medx_contracts.outputs import Findings, FindingStatus, MedicationIssue, MedicationIssues, MedicationIssueType

from ..ports import CallBudget, FailureKind, NodeFailure, NodeResult
from .pharma_rules import ALLERGY_ALIASES, DICTIONARY_VERSION, DOSE_UNITS_TO_MG, DRUGS, Drug

PROVIDER_NAME = "rules:pharma"
LOGIC_VERSION = "2"
"""1: first rules. 2: all encounter orders, allergy reaction text and combination names, coverage issues."""
RULES_VERSION = f"logic-{LOGIC_VERSION}+{DICTIONARY_VERSION}"

ISSUE_TYPE_UNCHECKED = MedicationIssueType.OMISSION
"""Contract gap: there is no "not checked" or "unverified drug" type. A check the rules could not
make is an omission, told apart by its rule_id (`pharma.not_in_dictionary*`, `pharma.identity_unclear`,
`pharma.allergy_not_in_dictionary`, `pharma.intake_missing`, `pharma.dose_not_compared`)."""
ISSUE_TYPE_NOT_IN_DICTIONARY = ISSUE_TYPE_UNCHECKED

_DUP, _DOSE, _ALLERGY = (MedicationIssueType.DUPLICATE_THERAPY, MedicationIssueType.DOSE_MISMATCH,
                         MedicationIssueType.ALLERGY_CONFLICT)


# ---------------------------------------------------------------- normalising names, doses, allergies


def _norm(text: str) -> str:
    text = re.sub(r"\s*[/+]\s*", "/", text.strip().lower())
    return re.sub(r"\s+", " ", text)


_INDEX: dict[str, Drug] = {_norm(name): d for d in DRUGS.values() for name in (d.key, *d.aliases)}


def _lookup(text: str | None) -> Drug | None:
    if not text:
        return None
    name = _norm(text)
    for candidate in (name, re.sub(r"\s+\d.*$", "", name)):  # a trailing strength is ignored
        if candidate in _INDEX:
            return _INDEX[candidate]
    return None


def candidates(entry: MedicationEntry) -> tuple[Drug, ...]:
    """The distinct dictionary drugs named by an entry's generic name and name (0, 1 or 2)."""
    found = [d for d in (_lookup(entry.generic_name), _lookup(entry.name)) if d is not None]
    return tuple(dict.fromkeys(found))


def resolve(entry: MedicationEntry) -> Drug | None:
    """The dictionary drug for an entry. When the generic name and name differ, the one whose
    ingredients contain the other's wins (Augmentin with generic name amoxicillin is the combination);
    otherwise the generic name's."""
    found = candidates(entry)
    for d in found:
        if all(set(o.ingredients) <= set(d.ingredients) for o in found):
            return d
    return found[0] if found else None


def dose_mg(entry: MedicationEntry) -> float | None:
    if entry.dose_value is None or not entry.dose_unit:
        return None
    factor = DOSE_UNITS_TO_MG.get(entry.dose_unit.strip().lower())
    return None if factor is None else entry.dose_value * factor


_ALLERGY_WORDS = re.compile(r"\b(allergic to|allergy to|allergic|allergy)\b|แพ้ยา|แพ้")


_SPLIT = re.compile(r"[,;]|\s+(?:and|or|และ|หรือ)\s+")  # between allergies
_REACTION = re.compile(r":|\s-\s|\s->\s|→")  # an allergy, then its reaction


def _alias(term: str) -> str:
    term = re.sub(r"\s+", " ", term).strip(" .,:;-")
    return ALLERGY_ALIASES.get(term, term)


def covers(term: str, drug: Drug) -> bool:
    """True if an allergy term covers the drug (ingredient, name, alias, class or allergy group)."""
    names = {drug.key, *drug.ingredients, *drug.aliases, drug.drug_class, *drug.allergy_groups}
    return term in names or (term.endswith("s") and term[:-1] in names)


def known_term(term: str) -> bool:
    return any(covers(term, d) for d in DRUGS.values())


def allergy_terms(text: str) -> list[str]:
    """The allergy terms in one recorded allergy, without reaction text.

    "amoxicillin (rash)", "penicillin: hives" and "amoxicillin rash" give the drug term; "penicillin
    and sulfa" gives both. A part that matches nothing in the dictionary is kept as written, so it can
    be reported as unchecked rather than dropped."""
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text.lower())
    text = _ALLERGY_WORDS.sub(" ", text)
    terms: list[str] = []
    for allergy in _SPLIT.split(text):
        part = _alias(next((x for x in _REACTION.split(allergy) if x.strip(" .,:;-")), ""))
        if not part:
            continue
        if known_term(part):
            terms.append(part)
            continue
        words = part.split(" ")
        lead = next((t for n in range(len(words) - 1, 0, -1) if known_term(t := _alias(" ".join(words[:n])))), None)
        terms.append(lead or part)
    return list(dict.fromkeys(terms))


def allergy_term(text: str) -> str:
    """The first allergy term in a recorded allergy (see allergy_terms)."""
    terms = allergy_terms(text)
    return terms[0] if terms else ""


# ---------------------------------------------------------------- the handler


@dataclass(frozen=True)
class Line:
    """One medication line and where it came from."""

    source_id: str
    source_kind: str
    index: int
    entry: MedicationEntry
    drug: Drug | None
    named: tuple[Drug, ...] = ()
    """Every dictionary drug the entry names (allergies are checked against all of them)."""

    @property
    def ref(self) -> tuple[str, int]:
        return self.source_id, self.index

    @property
    def shown(self) -> str:
        dose = f" {self.entry.dose_value:g} {self.entry.dose_unit or ''}".rstrip() if self.entry.dose_value is not None \
            else ""
        return f"{self.entry.name}{dose}"


class _Issues:
    """Collects issues in order, merging repeats of the same finding from different source lists."""

    def __init__(self) -> None:
        self.by_key: dict[tuple, MedicationIssue] = {}

    def has(self, key: tuple) -> bool:
        return key in self.by_key

    def add(self, key: tuple, issue_type: MedicationIssueType, rule_id: str, lines: list[Line], explanation: str,
            extra_sources: list[str] = ()) -> None:
        sources = [*(ln.source_id for ln in lines), *extra_sources]
        drugs = [ln.entry for ln in lines]
        old = self.by_key.get(key)
        if old is not None:
            sources = [*old.conflicting_sources, *sources]
            drugs = [*old.drugs, *(d for d in drugs if d not in old.drugs)]
            explanation = old.explanation or explanation
        self.by_key[key] = MedicationIssue(issue_type=issue_type, rule_id=rule_id, drugs=drugs,
                                           conflicting_sources=list(dict.fromkeys(sources)), explanation=explanation)

    def all(self) -> list[MedicationIssue]:
        return list(self.by_key.values())


def _line(source_id: str, kind: str, index: int, entry: MedicationEntry) -> Line:
    return Line(source_id, kind, index, entry, resolve(entry), candidates(entry))


def _lines(inputs: list) -> tuple[list[Line], list[Line], list[tuple[str, str]], list[str]]:
    """(order lines, compared lines, (allergy term, source id) pairs, ids read)."""
    orders: list[Line] = []
    compared: list[Line] = []
    allergies: list[tuple[str, str]] = []
    read: list[str] = []
    for x in inputs:
        if isinstance(x, MedicationList):
            read.append(x.item_id)
            target = orders if x.list_kind is MedicationListKind.NEW_ORDER else compared
            target += [_line(x.item_id, x.list_kind.value, i, e) for i, e in enumerate(x.entries)]
        elif isinstance(x, Findings):
            read.append(x.output_id)
            compared += [_line(x.output_id, "intake", i, e) for i, e in enumerate(x.medications)]
            texts = [*x.allergies, *(f.label for f in x.findings if f.status is FindingStatus.PRESENT
                                     and re.search(r"allerg|แพ้", f.label.lower()))]
            terms = dict.fromkeys(t for text in texts for t in allergy_terms(text))
            allergies += [(t, x.output_id) for t in terms if t]
    return orders, compared, allergies, read


def _check_order(line: Line, allergies: list[tuple[str, str]], issues: _Issues) -> None:
    drug = line.drug
    if drug is None:
        issues.add(("unknown", line.ref), ISSUE_TYPE_NOT_IN_DICTIONARY, "pharma.not_in_dictionary", [line],
                   f"{line.shown} is not in the synthetic drug dictionary ({DICTIONARY_VERSION}); no dose, "
                   "duplicate or allergy rule could check it. Please verify it by hand.")
        names = " ".join(_norm(t) for t in (line.entry.generic_name, line.entry.name) if t)
        for term, source in allergies:
            if len(term) >= 4 and term in names:
                issues.add(("allergy", line.ref, term), _ALLERGY, "pharma.allergy_conflict.name", [line],
                           f"{line.shown} is not in the dictionary, but its name contains the recorded allergy "
                           f"'{term}'.", [source])
        return
    if len(line.named) > 1 and drug is line.named[0] and not all(
            set(o.ingredients) <= set(drug.ingredients) for o in line.named):
        issues.add(("identity", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.identity_unclear", [line],
                   f"{line.entry.name} (generic name {line.entry.generic_name}) names different drugs in the "
                   f"dictionary: {', '.join(d.key for d in line.named)}. Allergy checks used all of them; "
                   "the other rules used the generic name. Please confirm the drug.")
    mg = dose_mg(line.entry)
    low, high = drug.dose_mg
    if mg is None:
        issues.add(("dose", line.ref), _DOSE, "pharma.dose_unchecked", [line],
                   f"{line.shown}: the dose is missing or not in mg, g or mcg, so it was not checked against "
                   f"the range {low:g}-{high:g} mg per dose.")
    elif not low <= mg <= high:
        issues.add(("dose", line.ref), _DOSE, "pharma.dose_out_of_range", [line],
                   f"{line.shown} ({mg:g} mg) is outside the dictionary range {low:g}-{high:g} mg per dose.")
    for term, source in allergies:
        hit = next((d for d in (drug, *line.named) if covers(term, d)), None)
        if hit is not None:
            issues.add(("allergy", line.ref, term), _ALLERGY, "pharma.allergy_conflict", [line],
                       f"{line.shown} ({hit.key}, {hit.drug_class}) conflicts with the recorded allergy '{term}'.",
                       [source])


def _check_pair(a: Line, b: Line, issues: _Issues, *, compared: bool) -> None:
    """Rules on an order line `a` and another line `b` (an order when `compared` is False)."""
    da, db = a.drug, b.drug
    assert da is not None and db is not None
    pair = (a.ref, db.key) if compared else (a.ref, b.ref)
    where = f"the {b.source_kind.replace('_', '-')} list" if compared else "another new order"
    if da.key == db.key and compared:
        ma, mb = dose_mg(a.entry), dose_mg(b.entry)
        if ma is not None and mb is not None and ma != mb:
            # One issue per conflicting dose: lists that agree on the other dose merge into it.
            issues.add(("dose_list", *pair, mb), _DOSE, "pharma.dose_differs_from_list", [a, b],
                       f"{a.shown} is ordered, but a compared list has {b.entry.name} at {mb:g} mg. "
                       "Check the intended dose.")
        elif ma is not None and mb is None:
            issues.add(("dose_nc", a.ref, b.ref), ISSUE_TYPE_UNCHECKED, "pharma.dose_not_compared", [a, b],
                       f"{a.shown} is ordered and {where} has {b.shown}, whose dose is missing or not in mg, g "
                       "or mcg, so the doses were not compared.")
    elif set(da.ingredients) & set(db.ingredients):
        shared = ", ".join(sorted(set(da.ingredients) & set(db.ingredients)))
        issues.add(("dup", *pair), _DUP, "pharma.duplicate.same_ingredient", [a, b],
                   f"{a.shown} and {b.shown} ({where}) share {shared}.")
    elif da.drug_class == db.drug_class:
        issues.add(("dup", *pair), _DUP, "pharma.duplicate.same_class", [a, b],
                   f"{a.shown} and {b.shown} ({where}) are both {da.drug_class}.")


def reconcile(inputs: list) -> tuple[list[MedicationIssue], list[str]] | None:
    """(issues, ids read), or None if no new-order list reached the node."""
    orders, compared, allergies, read = _lines(inputs)
    if not any(isinstance(x, MedicationList) and x.list_kind is MedicationListKind.NEW_ORDER for x in inputs):
        return None
    issues = _Issues()
    for i, line in enumerate(orders):
        _check_order(line, allergies, issues)
        if line.drug is None:
            continue
        for other in orders[i + 1:]:
            if other.drug is not None:
                _check_pair(line, other, issues, compared=False)
        for other in compared:
            if other.drug is not None:
                _check_pair(line, other, issues, compared=True)
    for other in compared:
        if other.drug is None:
            issues.add(("unknown", other.ref), ISSUE_TYPE_UNCHECKED, "pharma.not_in_dictionary.compared",
                       [other], f"{other.shown} on the {other.source_kind.replace('_', '-')} list is not in the "
                       f"synthetic drug dictionary ({DICTIONARY_VERSION}), so the new orders were not compared "
                       "with it. Please verify it by hand.")
    if not orders:  # an empty order list: nothing to check, and an issue needs a drug
        return issues.all(), read
    for term, source in allergies:
        if not known_term(term) and not any(issues.has(("allergy", o.ref, term)) for o in orders):
            issues.add(("allergy_unknown", term), ISSUE_TYPE_UNCHECKED, "pharma.allergy_not_in_dictionary", orders,
                       f"The recorded allergy '{term}' matches no drug, class or allergy group in the synthetic "
                       f"dictionary ({DICTIONARY_VERSION}), so the orders were not checked against it. Please "
                       "check it by hand.", [source])
    if not any(isinstance(x, Findings) for x in inputs):
        issues.add(("intake_missing",), ISSUE_TYPE_UNCHECKED, "pharma.intake_missing", orders,
                   "No intake Findings reached the Pharma Agent (no intake, or Reader: Text failed), so the orders "
                   "were not checked against intake allergies or intake medications. Check allergies by hand.")
    return issues.all(), read


async def run_pharma(node: GraphNode, ctx: RunContext, inputs: list,
                     budget: CallBudget | None = None) -> NodeResult | NodeFailure:
    if (node.provider.name, node.provider.model_version) != (PROVIDER_NAME, RULES_VERSION):
        return NodeFailure(FailureKind.UNSUPPORTED,
                           f"this handler is {PROVIDER_NAME} {RULES_VERSION}, not the graph's Provider")
    result = reconcile(inputs)
    if result is None:
        return NodeFailure(FailureKind.INVALID_INPUT, "no new-order MedicationList reached the Pharma Agent")
    issues, read = result
    out = MedicationIssues(
        output_id=f"{ctx.id_prefix}-issues", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
        data_policy=inputs_policy(inputs), cites=read, issues=issues,
    )
    return NodeResult(outputs=[out])
