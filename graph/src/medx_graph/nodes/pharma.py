"""Pharma Agent (T3) with the Rules Provider: deterministic medication reconciliation.

The local TMT path compares exact substance IDs and documented regimens for the same formulation.
The bundled synthetic dictionary supports the demo when TMT is unavailable. Both paths send
source-linked suggestions to the pharmacist checkpoint and require clinical review.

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
| `pharma.dose_unchecked` | not_checked | an ordered dose is missing or not in mg, g or mcg |
| `pharma.dose_out_of_range` | dose_mismatch | an ordered dose is outside the dictionary's per-dose range |
| `pharma.dose_differs_from_list` | dose_mismatch | the same drug is on a compared list with a different dose |
| `pharma.allergy_conflict` | allergy_conflict | an ordered drug's ingredient, class or allergy group matches a known allergy |
| `pharma.allergy_conflict.name` | allergy_conflict | an unknown ordered drug's name contains a known allergy term |
| `pharma.tmt.allergy_overlap` | allergy_conflict | (TMT) an order and a recorded allergy share TMT substance IDs |
| `pharma.tmt.allergy_class` | allergy_conflict | (TMT + FEST) an order is in the WHO ATC class a recorded allergy names or belongs to |
| `pharma.tmt.allergy_class.name` | allergy_conflict | (TMT + FEST) an unresolved order's name contains a member of that class |
| `pharma.tmt.allergy_not_checked` | not_checked | (TMT) a recorded allergy, or some orders, could not be checked by substance or class |
| `pharma.duplicate.same_ingredient` | duplicate_therapy | two different lines share an ingredient (or one drug is ordered twice) |
| `pharma.duplicate.same_class` | duplicate_therapy | two different drugs share a therapeutic class |

The same drug at the same dose on an order and a prior list is a continuation, not an issue.
Every issue lists in `conflicting_sources` the input ids it came from: MedicationList item ids
and, for intake medications and allergies, the Reader: Text Findings output id. Nothing is
silently passed: a drug the dictionary does not know is always reported.

The handler refuses (`unsupported`) a Provider whose name or version is not its own. RULES_VERSION
names both the rule logic (LOGIC_VERSION) and the dictionary, so a change to either is a new
CacheKey. Bump LOGIC_VERSION with any change to this file's rules.

A class match (see `allergy_classes.py`) is a possible conflict for the pharmacist to judge, never a block.

FEST pair screening is a separate structured report over selected active orders (DESIGN.md C10).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from itertools import combinations, product

from medx_contracts.common import MedicationEntry
from medx_contracts.data import (
    AllergyHistory,
    AllergyStatus,
    ClinicalText,
    HomeMedicationReview,
    HomeMedicationUse,
    MedicationList,
    MedicationListKind,
)
from medx_contracts.graph import GraphNode
from medx_contracts.medication_screening import FestScreeningRow
from medx_contracts.model_io import RunContext, inputs_policy
from medx_contracts.outputs import Findings, FindingStatus, MedicationIssue, MedicationIssues, MedicationIssueType

from ..ports import CallBudget, FailureKind, NodeFailure, NodeResult
from .allergy_classes import CLASSES, AllergyClass, ingredient_atcs, named_class, named_member
from .ddinter import DDInterIndex
from .fest import FEST_ROUTES, FestIndex, screen_medications
from .pharma_rules import ALLERGY_ALIASES, DICTIONARY_VERSION, DOSE_UNITS_TO_MG, DRUGS, Drug
from .tmt import Catalogue, Identity, name_key

PROVIDER_NAME = "rules:pharma"
LOGIC_VERSION = "9"
RULES_VERSION = f"logic-{LOGIC_VERSION}+{DICTIONARY_VERSION}"

ISSUE_TYPE_UNCHECKED = MedicationIssueType.NOT_CHECKED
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
    allergy_drug = _lookup(term)
    return (term in names or (term.endswith("s") and term[:-1] in names)
            or (allergy_drug is not None and bool(set(allergy_drug.ingredients) & set(drug.ingredients))))


def known_term(term: str) -> bool:
    return any(covers(term, d) for d in DRUGS.values())


def allergy_terms(text: str, known: Callable[[str], bool] = known_term) -> list[str]:
    """The allergy terms in one recorded allergy, without reaction text.

    "amoxicillin (rash)", "penicillin: hives" and "amoxicillin rash" give the drug term; "penicillin
    and sulfa" gives both. A part that matches nothing in the dictionary is kept as written, so it can
    be reported as unchecked rather than dropped."""
    if known(name_key(text)):
        return [name_key(text)]
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", text.lower())
    text = _ALLERGY_WORDS.sub(" ", text)
    terms: list[str] = []
    for allergy in _SPLIT.split(text):
        part = _alias(next((x for x in _REACTION.split(allergy) if x.strip(" .,:;-")), ""))
        if not part:
            continue
        if known(part):
            terms.append(part)
            continue
        words = part.split(" ")
        lead = next((t for n in range(len(words) - 1, 0, -1) if known(t := _alias(" ".join(words[:n])))), None)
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
    tmt: Identity | None = None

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


def _line(source_id: str, kind: str, index: int, entry: MedicationEntry, catalogue: Catalogue | None) -> Line:
    if catalogue is not None:
        return Line(source_id, kind, index, entry, None, tmt=catalogue.resolve(entry))
    return Line(source_id, kind, index, entry, resolve(entry), candidates(entry))


def _tmt_intake_term(text: str, catalogue: Catalogue) -> str:
    term = name_key(text)
    if catalogue.recognizes_allergy(term):
        return term
    # Accept a trailing reaction annotation on an otherwise exact name.
    candidate = re.sub(r"\s*\((?:rash|hives|urticaria|ผื่น|ลมพิษ)\)$", "", term).strip()
    return candidate if catalogue.recognizes_allergy(candidate) or named_class(candidate) else term


def _lines(inputs: list, catalogue: Catalogue | None) -> tuple[list[Line], list[Line], list[tuple[str, str]], list[str]]:
    """(order lines, compared lines, (allergy term, source id) pairs, ids read)."""
    orders: list[Line] = []
    compared: list[Line] = []
    allergies: list[tuple[str, str]] = []
    read: list[str] = []
    review = next((item for item in inputs if isinstance(item, HomeMedicationReview)), None)
    later_text_ids = {item.item_id for item in inputs if isinstance(item, ClinicalText)}
    for x in inputs:
        if isinstance(x, MedicationList):
            read.append(x.item_id)
            if x.list_kind is MedicationListKind.NEW_ORDER:
                orders += [_line(x.item_id, x.list_kind.value, i, e, catalogue) for i, e in enumerate(x.entries)]
            elif x.list_kind is not MedicationListKind.DISPENSED and (
                review is None or x.available_at >= review.available_at
            ):
                compared += [_line(x.item_id, x.list_kind.value, i, e, catalogue) for i, e in enumerate(x.entries)]
        elif isinstance(x, HomeMedicationReview):
            read.append(x.item_id)
            compared += [
                _line(x.item_id, "reviewed_home", i, decision.medication, catalogue)
                for i, decision in enumerate(x.entries) if decision.current_use is HomeMedicationUse.TAKING
            ]
        elif isinstance(x, (AllergyHistory, ClinicalText)):
            read.append(x.item_id)
        elif isinstance(x, Findings):
            read.append(x.output_id)
            if review is None or not later_text_ids.isdisjoint(x.cites):
                compared += [_line(x.output_id, "intake", i, e, catalogue) for i, e in enumerate(x.medications)]
            texts = [*x.allergies, *(f.label for f in x.findings if f.status is FindingStatus.PRESENT
                                     and re.search(r"allerg|แพ้", f.label.lower()))]
            if catalogue is None:
                terms = dict.fromkeys(term for text in texts for term in allergy_terms(text))
            else:
                terms = dict.fromkeys(_tmt_intake_term(text, catalogue) for text in texts)
            allergies += [(t, x.output_id) for t in terms if t]
    return orders, compared, allergies, read


def _allergy_evidence(inputs: list, intake: list[tuple[str, str]], orders: list[Line],
                      issues: _Issues, catalogue: Catalogue | None) -> list[tuple[str, str]]:
    histories = [item for item in inputs if isinstance(item, AllergyHistory)]
    uncertain = [item.output_id for item in inputs if isinstance(item, Findings) and any(
        f.status is FindingStatus.UNCERTAIN and re.search(r"allerg|แพ้", f.label.lower()) for f in item.findings
    )]
    if uncertain:
        issues.add(("intake_uncertain",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_intake_uncertain", orders,
                   "Intake reports an uncertain allergy. Confirm the history with the patient.", uncertain)
    if not histories:
        finding_ids = [item.output_id for item in inputs if isinstance(item, Findings)]
        if catalogue is not None and finding_ids and not intake and not uncertain:
            issues.add(("history_undocumented",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_history_undocumented", orders,
                       "Intake gives no allergy terms and staff have not confirmed an allergy history.", finding_ids)
        return intake
    definitive = [item for item in histories if item.status is not AllergyStatus.UNKNOWN]
    sources = [item.item_id for item in histories]
    unknown = any(item.status is AllergyStatus.UNKNOWN for item in histories)
    if unknown:
        issues.add(("history_unknown",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_history_unknown", orders,
                   "Staff recorded an unknown allergy history. Verify earlier and intake reports.", sources)
    assessments = {(item.status, frozenset(map(name_key, item.allergens))) for item in definitive}
    if len(assessments) > 1:
        issues.add(("history_conflict",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_histories_disagree", orders,
                   "Staff assessments with the same clinical time disagree. Verify the current list.", sources)
    recorded = [(name_key(name), item.item_id) for item in definitive for name in item.allergens]
    terms = {term for term, _ in recorded}
    differing = [source for term, source in intake if term not in terms]
    if differing and definitive and not unknown:
        issues.add(("intake_differs",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_intake_differs", orders,
                   "Intake reports an allergy absent from the assessed list. Reconcile both sources.",
                   [*sources, *differing])
    if recorded and catalogue is None:
        issues.add(("no_tmt",), ISSUE_TYPE_UNCHECKED, "pharma.allergy_tmt_unavailable", orders,
                   "TMT is unavailable for the staff-recorded allergy list. Check these allergens manually: "
                   + ", ".join(sorted(terms)), sources)
        recorded = []
    # Keep independent intake evidence when it conflicts. The discrepancy identifies its status for review.
    return recorded + [(term, source) for term, source in intake if unknown or term not in terms]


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
        issues.add(("dose", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.dose_unchecked", [line],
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


_DAILY_FREQUENCIES = {
    "daily": 1, "once daily": 1, "qd": 1, "bid": 2, "twice daily": 2,
    "tid": 3, "three times daily": 3, "qid": 4, "four times daily": 4,
}
_TIMES_PER_DAY = re.compile(r"(?:วันละ\s*([1-9])\s*ครั้ง|([1-9])\s*times?\s+(?:per|a)\s+day)")


def _daily_count(value: str | None) -> int | None:
    text = name_key(value or "").translate(str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789"))
    match = _TIMES_PER_DAY.fullmatch(text)
    return int(match[1] or match[2]) if match else _DAILY_FREQUENCIES.get(text)


def _tmt_pair(a: Line, b: Line, issues: _Issues, *, prior: bool) -> None:
    assert a.tmt is not None and b.tmt is not None
    left, right = dict(a.tmt.substances), dict(b.tmt.substances)
    shared = left.keys() & right.keys()
    if not shared:
        return
    key = (a.ref, b.ref)
    if not prior or left.keys() != right.keys():
        names = ", ".join(left[code] for code in sorted(shared))
        issues.add(("tmt_dup", *key), _DUP, "pharma.tmt.shared_substance", [a, b],
                   f"{a.shown} and {b.shown} share TMT substance IDs for {names}. "
                   "Verify whether the overlap is intended.")
        return
    routes = {name_key(line.entry.route) for line in (a, b) if line.entry.route}
    if a.tmt.gpu is None or a.tmt.gpu != b.tmt.gpu or len(routes) > 1:
        issues.add(("tmt_form", *key), ISSUE_TYPE_UNCHECKED, "pharma.tmt.regimen_not_compared", [a, b],
                   "These entries share a composition, but their formulations or routes do not support "
                   "a direct regimen comparison.")
        return
    first, second = dose_mg(a.entry), dose_mg(b.entry)
    if first is None or second is None:
        issues.add(("tmt_dose", *key), ISSUE_TYPE_UNCHECKED, "pharma.tmt.dose_not_compared", [a, b],
                   "A documented comparable mass per dose is missing from at least one entry.")
    elif first != second:
        issues.add(("tmt_dose", *key), _DOSE, "pharma.tmt.dose_differs_from_list", [a, b],
                   f"The same TMT generic unit has different documented doses: {a.shown} and {b.shown}.")
    first_count, second_count = _daily_count(a.entry.frequency), _daily_count(b.entry.frequency)
    if first_count is not None and second_count is not None and first_count != second_count:
        issues.add(("tmt_frequency", *key), MedicationIssueType.FREQUENCY_MISMATCH,
                   "pharma.tmt.frequency_differs_from_list", [a, b],
                   f"The same TMT generic unit has different documented frequencies: "
                   f"{a.entry.frequency} and {b.entry.frequency}.")
    elif (a.entry.frequency or b.entry.frequency) and (first_count is None or second_count is None):
        issues.add(("tmt_frequency", *key), ISSUE_TYPE_UNCHECKED, "pharma.tmt.frequency_not_compared", [a, b],
                   "A documented comparable daily frequency is missing from at least one entry.")


def _line_atcs(line: Line, catalogue: Catalogue, fest: FestIndex) -> tuple[frozenset[str], bool]:
    """(WHO ATC codes, whether every constituent has one) for an order with a TMT identity."""
    assert line.tmt is not None
    selected = catalogue.selected(line.entry)
    mapped = fest.products.get(selected.tpu) if selected is not None else None
    product = mapped.atcs if mapped is not None and mapped.ddi_status == "mapped" else frozenset()
    each = [ingredient_atcs(fest.routes, name) for _, name in line.tmt.substances]
    complete = bool(line.tmt.substances) and (bool(product) or all(each))
    return product.union(*each), complete


def _allergy_classes(term: str, allergy: Identity, fest: FestIndex) -> list[tuple[AllergyClass, str | None]]:
    """(class, the allergy's own ATC or None when the term names the class) for a recorded allergy."""
    named = named_class(term)
    if named is not None:
        return [(named, None)]
    if allergy.reason:
        return []
    atcs = frozenset().union(*(ingredient_atcs(fest.routes, name) for _, name in allergy.substances))
    return [(scope, hit[0]) for cls in CLASSES
            if (scope := cls.derived()) is not None and (hit := scope.group_of(atcs)) is not None]


def _check_allergy_class(term: str, source: str, allergy: Identity, orders: list[Line], issues: _Issues,
                         catalogue: Catalogue, fest: FestIndex) -> None:
    """Report orders in the allergy's drug class as possible conflicts; list orders with no class as unchecked."""
    classes = _allergy_classes(term, allergy, fest)
    unchecked: list[Line] = []
    for line in orders:
        assert line.tmt is not None
        key = ("tmt_allergy", line.ref, term)
        if not classes or issues.has(key):
            continue
        atcs, complete = _line_atcs(line, catalogue, fest)
        hit = next(((cls, found, why) for cls, why in classes if (found := cls.group_of(atcs)) is not None), None)
        if hit is not None:
            cls, (atc, group), why = hit
            basis = (f"the recorded allergy '{term}' names that class" if why is None
                     else f"so is the recorded allergy '{term}' ({why})")
            issues.add(key, _ALLERGY, "pharma.tmt.allergy_class", [line],
                       f"{line.shown} is one of the {cls.label} (WHO ATC {atc}, group {group}), and {basis}. "
                       "This is a possible allergy conflict. Judge the cross-reactivity risk.", [source])
            continue
        if line.tmt.reason:
            text = " ".join(name for name in (line.entry.generic_name, line.entry.name) if name)
            named = next(((cls, found) for cls, _ in classes
                          if (found := named_member(text, fest.routes, cls)) is not None), None)
            if named is not None:
                cls, (ingredient, atc) = named
                issues.add(key, _ALLERGY, "pharma.tmt.allergy_class.name", [line],
                           f"{line.shown} has no confirmed TMT identity, but its name contains {ingredient}, one of "
                           f"the {cls.label} (WHO ATC {atc}). The recorded allergy is '{term}'. This is a possible "
                           "allergy conflict. Confirm the product and judge the risk.", [source])
                continue
        if allergy.reason and (line.tmt.reason or not complete):
            unchecked.append(line)
    if unchecked:
        cls, _ = classes[0]
        issues.add(("tmt_allergy", term), ISSUE_TYPE_UNCHECKED, "pharma.tmt.allergy_not_checked", unchecked,
                   f"Recorded allergy '{term}' was checked as {cls.label} (WHO ATC {', '.join(cls.atc_groups)}). "
                   "FEST gives no drug class for these orders, so check them by hand.", [source])


def _screen_tmt(orders: list[Line], compared: list[Line], allergies: list[tuple[str, str]],
                issues: _Issues, catalogue: Catalogue, fest: FestIndex | None = None) -> None:
    for line in (*orders, *compared):
        assert line.tmt is not None
        if line.tmt.reason:
            issues.add(("tmt_identity", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.tmt.identity_not_checked", [line],
                       f"{line.shown} · {line.tmt.reason} Catalogue {catalogue.release}.")
    for term, source in allergies:
        allergy = catalogue.allergy(term)
        named = named_class(term)
        if allergy.reason and (named is None or fest is None):
            unavailable = "" if named is None else (
                f" FEST drug classes are unavailable, so the {named.label} class was not checked.")
            issues.add(("tmt_allergy", term), ISSUE_TYPE_UNCHECKED, "pharma.tmt.allergy_not_checked", orders,
                       f"Recorded allergy '{term}' needs independent review. {allergy.reason}{unavailable}", [source])
            continue
        allergy_ids = {code for code, _ in allergy.substances}
        for line in orders:
            assert line.tmt is not None
            shared = [name for code, name in line.tmt.substances if code in allergy_ids]
            if shared:
                issues.add(("tmt_allergy", line.ref, term), _ALLERGY, "pharma.tmt.allergy_overlap", [line],
                           f"{line.shown} and recorded allergy '{term}' share TMT substance IDs for "
                           f"{', '.join(shared)}. Verify which constituent caused the reaction.", [source])
        if fest is not None:
            _check_allergy_class(term, source, allergy, orders, issues, catalogue, fest)
    for a, b in combinations(orders, 2):
        _tmt_pair(a, b, issues, prior=False)
    for a, b in product(orders, compared):
        _tmt_pair(a, b, issues, prior=True)


def draft_allergy_issues(catalogue: Catalogue, fest: FestIndex | None, allergens: list[str],
                         rows: list[FestScreeningRow]) -> list[MedicationIssue]:
    """Allergy issues for a prescription draft, by the same TMT rules the Pharma node runs after saving.

    Lets the prescriber see a conflict before the batch reaches pharmacy. Sources are the row ids plus "allergy".
    """
    orders = [_line(row.row_id, "draft", i, row.medication, catalogue) for i, row in enumerate(rows)]
    allergies = [(term, "allergy") for term in dict.fromkeys(name_key(a) for a in allergens) if term]
    issues = _Issues()
    _screen_tmt(orders, [], allergies, issues, catalogue, fest)
    unchecked = {"pharma.tmt.allergy_not_checked", "pharma.tmt.identity_not_checked"}
    return [i for i in issues.all() if i.issue_type is _ALLERGY or i.rule_id in unchecked]


def _route_key(route: str | None) -> str:
    name = name_key(route or "")
    return f"fest:{FEST_ROUTES[name]}" if name in FEST_ROUTES else name


def _check_home_review(inputs: list, orders: list[Line], issues: _Issues, catalogue: Catalogue | None) -> None:
    def substances(line: Line) -> frozenset[str]:
        return frozenset(code for code, _ in line.tmt.substances) if line.tmt is not None else frozenset()

    ordered: dict[frozenset[str], set[str]] = {}
    for order in orders:
        ordered.setdefault(substances(order), set()).add(_route_key(order.entry.route))
    unresolved_order = ordered.pop(frozenset(), None) is not None
    ordered_ingredients = frozenset().union(*ordered)
    order_sources = [item.item_id for item in inputs if isinstance(item, MedicationList)
                     and item.list_kind is MedicationListKind.NEW_ORDER]
    medication_text_ids = {source for item in inputs if isinstance(item, Findings) and item.medications
                           for source in item.cites}
    for review in (item for item in inputs if isinstance(item, HomeMedicationReview)):
        later_sources = [
            item.item_id for item in inputs
            if ((isinstance(item, ClinicalText) and (
                item.item_id in medication_text_ids or (item.extracted and item.extracted.medications)
            )) or (
                isinstance(item, MedicationList) and item.list_kind in {
                    MedicationListKind.PRIOR, MedicationListKind.PATIENT_REPORTED,
                }
            )) and item.available_at >= review.available_at
        ]
        if later_sources and orders:
            issues.add(("newer_home_evidence", review.item_id), ISSUE_TYPE_UNCHECKED, "pharma.home_review_update",
                       orders, "Medication evidence arrived after the reviewed home list. Verify current use before "
                       "including any new entries in interaction screening.", [review.item_id, *later_sources])
        for i, decision in enumerate(review.entries):
            line = _line(review.item_id, "reviewed_home", i, decision.medication, catalogue)
            if decision.current_use is HomeMedicationUse.UNSURE:
                issues.add(("home_use", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.home_use_unsure", [line],
                           "Current use is uncertain. Verify whether this medicine overlaps the new orders.")
            ingredient_ids = substances(line)
            route = _route_key(line.entry.route)
            order_routes = ordered.get(ingredient_ids, set())
            if not decision.expected_order or (order_routes and (not route or route in order_routes or "" in order_routes)):
                continue
            if not ingredient_ids or unresolved_order:
                issues.add(("home_expected", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.expected_order_not_checked", [line],
                           "An order is expected by the care plan, but a medicine identity is unresolved.", order_sources)
            elif ingredient_ids & ordered_ingredients:
                issues.add(("home_expected", line.ref), ISSUE_TYPE_UNCHECKED, "pharma.expected_order_substitution",
                           [line], "The new orders include related ingredients. Verify whether the substitution "
                           "covers the documented care plan.", order_sources)
            else:
                issues.add(("home_expected", line.ref), MedicationIssueType.OMISSION, "pharma.expected_order_missing",
                           [line], "The documented care plan expects an order for this home medicine. "
                           "Clarify the missing order with the prescriber.", order_sources)


def reconcile(inputs: list, catalogue: Catalogue | None = None,
              fest: FestIndex | None = None) -> tuple[list[MedicationIssue], list[str]] | None:
    """(issues, ids read), or None if no new-order list reached the node."""
    orders, compared, allergies, read = _lines(inputs, catalogue)
    if not any(isinstance(x, MedicationList) and x.list_kind is MedicationListKind.NEW_ORDER for x in inputs):
        return None
    issues = _Issues()
    _check_home_review(inputs, orders, issues, catalogue)
    if not orders:
        return issues.all(), read
    allergies = _allergy_evidence(inputs, allergies, orders, issues, catalogue)
    if catalogue is not None:
        _screen_tmt(orders, compared, allergies, issues, catalogue, fest)
        _check_intake(inputs, issues, orders)
        return issues.all(), read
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
    for term, source in allergies:
        if not known_term(term) and not any(issues.has(("allergy", o.ref, term)) for o in orders):
            issues.add(("allergy_unknown", term), ISSUE_TYPE_UNCHECKED, "pharma.allergy_not_in_dictionary", orders,
                       f"The recorded allergy '{term}' matches no drug, class or allergy group in the synthetic "
                       f"dictionary ({DICTIONARY_VERSION}), so the orders were not checked against it. Please "
                       "check it by hand.", [source])
    _check_intake(inputs, issues, orders)
    return issues.all(), read


def _check_intake(inputs: list, issues: _Issues, orders: list[Line]) -> None:
    if not any(isinstance(x, Findings) for x in inputs):
        issues.add(("intake_missing",), ISSUE_TYPE_UNCHECKED, "pharma.intake_missing", orders,
                   "No intake Findings reached the Pharma Agent. Verify intake medications and any additional "
                   "patient-reported allergies.")


def rules_version(catalogue: Catalogue | None, fest: FestIndex | None = None,
                  ddinter: DDInterIndex | None = None) -> str:
    if catalogue is None:
        return RULES_VERSION
    key = f"fest:{fest.fingerprint}" if fest else catalogue.fingerprint
    if ddinter:
        key += f":ddinter:{ddinter.sha256}"
    return f"logic-{LOGIC_VERSION}+{catalogue.release}:{key}"


def _screening_rows(
    inputs: list, catalogue: Catalogue, fest: FestIndex | None = None,
) -> tuple[list[FestScreeningRow], set[str]]:
    orders = [
        FestScreeningRow(row_id=f"{item.item_id}:{i}", source_id=item.item_id, medication=entry)
        for item in inputs if isinstance(item, MedicationList) and item.list_kind is MedicationListKind.NEW_ORDER
        for i, entry in enumerate(item.entries)
    ]
    def formulation(entry: MedicationEntry) -> tuple | None:
        selected = catalogue.selected(entry)
        if selected is None or not selected.gpu or selected.coverage != "complete":
            return None
        mapped = fest.products.get(selected.tpu) if fest else None
        mapping = (mapped.ddi_status, mapped.form, mapped.route, mapped.atcs, mapped.composition_status,
                   frozenset(mapped.ingredients.items())) if mapped else None
        return selected.gpu, _route_key(entry.route), mapping

    seen = {match for row in orders if (match := formulation(row.medication)) is not None}
    home = []
    for review in (item for item in inputs if isinstance(item, HomeMedicationReview)):
        for i, decision in enumerate(review.entries):
            if decision.current_use is not HomeMedicationUse.TAKING:
                continue
            entry = decision.medication
            match = formulation(entry)
            if match is not None and match in seen:
                continue
            if match is not None:
                seen.add(match)
            home.append(FestScreeningRow(row_id=f"{review.item_id}:{i}", source_id=review.item_id, medication=entry))
    return [*orders, *home], {row.row_id for row in home}


async def run_pharma(node: GraphNode, ctx: RunContext, inputs: list,
                     budget: CallBudget | None = None, *, catalogue: Catalogue | None = None,
                     fest: FestIndex | None = None, ddinter: DDInterIndex | None = None) -> NodeResult | NodeFailure:
    version = rules_version(catalogue, fest, ddinter)
    if (node.provider.name, node.provider.model_version) != (PROVIDER_NAME, version):
        return NodeFailure(FailureKind.UNSUPPORTED,
                           f"this handler is {PROVIDER_NAME} {version}, not the graph's Provider")
    result = reconcile(inputs, catalogue, fest)
    if result is None:
        return NodeFailure(FailureKind.INVALID_INPUT, "no new-order MedicationList reached the Pharma Agent")
    issues, read = result
    screening = None
    if catalogue is not None:
        rows, home_ids = _screening_rows(inputs, catalogue, fest)
        screening = screen_medications(catalogue, rows, fest, ddinter, home_row_ids=home_ids)
    out = MedicationIssues(
        output_id=f"{ctx.id_prefix}-issues", graph_id=ctx.graph_id, node_id=ctx.node_id, produced_at=ctx.produced_at,
        data_policy=inputs_policy(inputs), cites=read, issues=issues, fest_screening=screening,
    )
    return NodeResult(outputs=[out])
