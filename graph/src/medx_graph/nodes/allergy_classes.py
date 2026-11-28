"""Drug classes for recorded allergies, matched through WHO ATC groups.

The TMT bundle lists substances but no drug class, and the DDInter export has no classes either.
The local FEST ingredient index (`ingredient-routes.json.gz`) gives each ingredient its WHO ATC codes,
so a class is a set of ATC groups. The only table kept here says which recorded allergy names mean
which ATC groups. Every code is from the WHO Collaborating Centre for Drug Statistics Methodology
ATC/DDD Index (https://atcddd.fhi.no/atc_ddd_index/), and each group has members in the FEST release.

A class match is only a *possible* allergy conflict for the pharmacist to judge. It never blocks an
order and never clears a check.

Each class has two scopes:
- `atc_groups` apply when staff record the class itself ("NSAIDs", "penicillin class").
- `derived_groups` apply when staff record one member (ibuprofen, amoxicillin). The recorded drug
  must be in this scope, and only orders in this scope are flagged. `()` means a single drug never
  suggests the class. The reason for each choice is next to the class.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

from .ingredient_routes import IngredientRoutes
from .tmt import name_key


@dataclass(frozen=True)
class AllergyClass:
    label: str
    atc_groups: tuple[str, ...]
    names: tuple[str, ...]
    derived_groups: tuple[str, ...] | None = None
    """Groups used when the allergy is to one member; None means the same as atc_groups."""

    def group_of(self, atcs: frozenset[str]) -> tuple[str, str] | None:
        """(matched ATC code, its group in this class), or None."""
        return next(((atc, group) for atc in sorted(atcs) for group in self.atc_groups if atc.startswith(group)), None)

    def derived(self) -> AllergyClass | None:
        """The class as suggested by an allergy to one member, or None if one member never suggests it."""
        if self.derived_groups is None:
            return self
        return replace(self, atc_groups=self.derived_groups) if self.derived_groups else None


_NSAID_NON_SELECTIVE = ("M01AA", "M01AB", "M01AC", "M01AE", "M01AG", "N02BA", "B01AC06")

# Narrow classes first: an order is reported once per allergy, under the first class it matches.
CLASSES = (
    # Penicillins share the beta-lactam ring and side chains; one penicillin suggests the class.
    AllergyClass("penicillins", ("J01C",), ("penicillin", "pcn", "เพนิซิลลิน", "เพนนิซิลลิน")),
    AllergyClass("cephalosporins", ("J01DB", "J01DC", "J01DD", "J01DE", "J01DI"),
                 ("cephalosporin", "เซฟาโลสปอริน")),
    AllergyClass("carbapenems", ("J01DH",), ("carbapenem",)),
    # Antibacterial sulfonamides only (J01EB-J01EE); trimethoprim alone (J01EA) and non-antibacterial
    # sulfonamides such as furosemide are left out because cross-reactivity with them is not established.
    AllergyClass("sulfonamide antibacterials", ("J01EB", "J01EC", "J01ED", "J01EE"),
                 ("sulfonamide", "sulfa", "sulpha", "sulfa drug", "sulpha drug", "ซัลฟา")),
    # NSAIDs: M01A without M01AX (glucosamine and other non-NSAIDs), topical (M02AA) and eye (S01BC)
    # NSAIDs, and the salicylates N02BA and B01AC06 (aspirin, antiplatelet dose). Aspirin is included
    # because cross-reactive NSAID hypersensitivity, including aspirin-exacerbated respiratory disease,
    # follows COX-1 inhibition, which aspirin shares. An allergy to one NSAID suggests only the
    # non-selective NSAIDs and aspirin: selective COX-2 inhibitors (coxibs, M01AH) are usually tolerated
    # in that pattern, and topical or eye products give low exposure. Coxibs are flagged only when staff
    # record NSAIDs as a class.
    AllergyClass("NSAIDs", (*_NSAID_NON_SELECTIVE, "M01AH", "M02AA", "S01BC"),
                 ("nsaid", "non-steroidal anti-inflammatory drug", "nonsteroidal anti-inflammatory drug",
                  "non-steroidal anti-inflammatory", "nonsteroidal anti-inflammatory", "เอ็นเสด"),
                 derived_groups=_NSAID_NON_SELECTIVE),
    # Opioids: N02A, the opioid antitussives (R05DA01 ethylmorphine, R05DA03 hydrocodone, R05DA04
    # codeine, R05DA12 acetyldihydrocodeine) and opioid-dependence opioids (N07BC01, 02, 05, 06, 51;
    # not lofexidine N07BC04). Dextromethorphan and noscapine are left out. Most opioid reactions are
    # histamine release rather than allergy, and phenylpiperidines (fentanyl, pethidine) or tramadol
    # are common alternatives, so one opioid suggests only the morphine-type phenanthrenes
    # (N02AA and the antitussive codes).
    AllergyClass("opioids", ("N02A", "R05DA01", "R05DA03", "R05DA04", "R05DA12", "N07BC01", "N07BC02",
                             "N07BC05", "N07BC06", "N07BC51"),
                 ("opioid", "opiate", "โอปิออยด์"),
                 derived_groups=("N02AA", "R05DA01", "R05DA03", "R05DA04", "R05DA12")),
    # ACE inhibitors and their combinations. Angioedema is a class effect, so one suggests the class.
    # Angiotensin II receptor blockers (C09C, C09D) are a different class and are not included.
    AllergyClass("ACE inhibitors", ("C09A", "C09B"),
                 ("ace inhibitor", "ace-inhibitor", "acei", "ace-i", "angiotensin-converting enzyme inhibitor")),
    # Quinolones (J01M) and quinolone eye drops (S01AE). Cross-reactivity between quinolones is
    # reported often enough that one suggests the class.
    AllergyClass("quinolone antibacterials", ("J01M", "S01AE"), ("fluoroquinolone", "quinolone")),
    # Macrolides (J01FA). Cross-reactivity between macrolides is uncommon, so one macrolide does not
    # suggest the class; staff record "macrolides" to flag all of them.
    AllergyClass("macrolides", ("J01FA",), ("macrolide",), derived_groups=()),
    # Tetracyclines (J01AA) share the four-ring core; one suggests the class. "tetracycline" alone is
    # a drug, so only the plural or "tetracycline class" names the class.
    AllergyClass("tetracyclines", ("J01AA",), ("tetracyclines", "กลุ่มเตตราไซคลิน")),
    # Aminoglycosides: J01G and oral neomycin (A07AA01). The 2-deoxystreptamine aminoglycosides
    # (J01GB, neomycin) cross-react often; streptomycin (J01GA) has a different core, so it is flagged
    # only when staff record the class.
    AllergyClass("aminoglycosides", ("J01G", "A07AA01"), ("aminoglycoside",),
                 derived_groups=("J01GB", "A07AA01")),
    # Aromatic anticonvulsants, by exact code: carbamazepine N03AF01, oxcarbazepine N03AF02,
    # eslicarbazepine N03AF04, phenytoin N03AB02 and its combinations N03AB52, fosphenytoin N03AB05,
    # phenobarbital N03AA02, primidone N03AA03 (metabolised to phenobarbital), lamotrigine N03AX09.
    # Severe skin reactions (SJS/TEN, DRESS) cross-react within this group, so one suggests the class.
    AllergyClass("aromatic anticonvulsants", ("N03AF01", "N03AF02", "N03AF04", "N03AB02", "N03AB52", "N03AB05",
                                              "N03AA02", "N03AA03", "N03AX09"),
                 ("aromatic anticonvulsant", "aromatic antiepileptic", "aromatic antiepileptic drug", "aromatic aed")),
    # Broad group: never derived from one drug, so a penicillin allergy does not flag cephalosporins.
    AllergyClass("beta-lactam antibacterials", ("J01C", "J01D"),
                 ("beta-lactam", "beta lactam", "β-lactam", "betalactam"), derived_groups=()),
)
_BY_NAME = {name: cls for cls in CLASSES for name in cls.names}
_EXTRA = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_SUFFIX = re.compile(r"\s+(?:class|group|antibiotics?|antibacterials?|allergy|drugs?)$")
_THAI_DRUG = re.compile(r"^(?:แพ้)?ยา(?=กลุ่ม)")  # "ยากลุ่ม…" (drug group …)
_THAI_GROUP = re.compile(r"^กลุ่ม\s*")


def named_class(term: str) -> AllergyClass | None:
    """The class a recorded allergy names: "Penicillin", "NSAIDs", "tetracycline class (rash)", "ยากลุ่มเอ็นเสด"."""
    key = _THAI_DRUG.sub("", " ".join(_EXTRA.sub(" ", name_key(term)).split()).strip(" .,:;-"))
    grouped = False
    for _ in range(2):
        plural = key[:-1] if key.endswith("s") else None
        for candidate in (key, plural, f"{key}s" if grouped else None):
            if candidate in _BY_NAME:
                return _BY_NAME[candidate]
        shorter = _THAI_GROUP.sub("", _SUFFIX.sub("", key)).strip()
        grouped, key = shorter != key, shorter
    return None


def _ingredient_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def ingredient_atcs(routes: IngredientRoutes, name: str) -> frozenset[str]:
    """Every WHO ATC code FEST gives an ingredient on any route (salts and synonyms resolved)."""
    key = _ingredient_key(name)
    if key not in routes.ingredients and key in routes.aliases:
        key = routes.aliases[key]["target"]
    if key not in routes.ingredients and key in routes.parents:
        key = routes.parents[key]["target"]
    atcs = {atc for by_atc in routes.ingredients.get(key, {}).values() for atc in by_atc}
    if oral := routes.explicitly_oral.get(key):
        atcs.add(oral["atc"])
    return frozenset(atcs)


def members(routes: IngredientRoutes, cls: AllergyClass) -> list[tuple[str, str]]:
    """(ingredient name, ATC) for each FEST ingredient in the class, longest name first."""
    found = [(name, hit[0]) for name in routes.ingredients
             if (hit := cls.group_of(ingredient_atcs(routes, name))) is not None]
    return sorted(found, key=lambda item: (-len(item[0]), item[0]))


def named_member(text: str, routes: IngredientRoutes, cls: AllergyClass) -> tuple[str, str] | None:
    """(ingredient, ATC) of a class member written as a whole word in free text, e.g. 'Amoxicillin 500mg cap'."""
    key = name_key(text)
    return next(((name, atc) for name, atc in members(routes, cls)
                 if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", key)), None)
