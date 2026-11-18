"""The Pharma Agent's drug dictionary, `pharma_rules synthetic-0.1` (data only, no logic).

SYNTHETIC, NOT CLINICALLY VALIDATED. About two dozen common drugs with their ingredients, one
therapeutic class, allergy groups and plain per-dose ranges, so the demo
and the tests have a working medication reconciliation. The content was written for testing, not
taken from a licensed drug database, and must not be used beyond synthetic data until a pharmacist
has reviewed it (DESIGN.md C10: there is no licensed drug knowledge base).

DICTIONARY_VERSION is part of the Pharma Agent Provider's model_version (`pharma.RULES_VERSION`),
so it lands in the CacheKey: any change to this file needs a new version.

Shape:
- `DRUGS`: key -> Drug. `ingredients` are lower-case generic names (a combination has several);
  `drug_class` is one therapeutic class, used for duplicate therapy; `allergy_groups` are the
  allergy terms that cover the drug (its class and wider groups such as beta-lactam);
  `aliases` are other names (brand, spelling, Thai); `dose_mg` is a plain (low, high) range per
  single dose in mg, route and frequency ignored.
- `ALLERGY_ALIASES`: other spellings of allergy terms (plural, Thai) -> the dictionary's term.
"""

from __future__ import annotations

from dataclasses import dataclass

DICTIONARY_NAME = "pharma_rules"
DICTIONARY_VERSION = "synthetic-0.1"


@dataclass(frozen=True)
class Drug:
    key: str
    ingredients: tuple[str, ...]
    drug_class: str
    dose_mg: tuple[float, float]
    allergy_groups: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()


def _d(key: str, drug_class: str, low: float, high: float, *, ingredients: tuple[str, ...] | None = None,
       groups: tuple[str, ...] = (), aliases: tuple[str, ...] = ()) -> Drug:
    return Drug(key=key, ingredients=ingredients or (key,), drug_class=drug_class, dose_mg=(low, high),
                allergy_groups=groups, aliases=aliases)


_DRUG_LIST: tuple[Drug, ...] = (
    # cardiovascular
    _d("amlodipine", "dihydropyridine_ccb", 2.5, 10, aliases=("norvasc",)),
    _d("nifedipine", "dihydropyridine_ccb", 10, 90, aliases=("adalat",)),
    _d("enalapril", "ace_inhibitor", 2.5, 20, groups=("ace inhibitor",)),
    _d("lisinopril", "ace_inhibitor", 2.5, 40, groups=("ace inhibitor",)),
    _d("losartan", "arb", 25, 100, aliases=("cozaar",)),
    _d("simvastatin", "statin", 5, 40, groups=("statin",)),
    _d("atorvastatin", "statin", 10, 80, groups=("statin",), aliases=("lipitor",)),
    _d("aspirin", "antiplatelet_cox", 75, 1000, groups=("salicylate", "nsaid"), aliases=("acetylsalicylic acid", "asa")),
    _d("clopidogrel", "antiplatelet_p2y12", 75, 600, aliases=("plavix",)),
    _d("warfarin", "vitamin_k_antagonist", 0.5, 10, aliases=("coumadin",)),
    _d("spironolactone", "potassium_sparing_diuretic", 12.5, 100),
    _d("furosemide", "loop_diuretic", 20, 80, aliases=("lasix", "frusemide")),
    # diabetes
    _d("metformin", "biguanide", 500, 1000, aliases=("glucophage",)),
    _d("glipizide", "sulfonylurea", 2.5, 20, groups=("sulfonylurea",)),
    # analgesics
    _d("paracetamol", "analgesic_antipyretic", 325, 1000, aliases=("acetaminophen", "tylenol")),
    _d("ibuprofen", "nsaid", 200, 800, groups=("nsaid",), aliases=("brufen", "advil")),
    _d("naproxen", "nsaid", 250, 500, groups=("nsaid",)),
    _d("tramadol", "opioid", 50, 100, groups=("opioid",)),
    # antibiotics
    _d("amoxicillin", "penicillin", 250, 1000, groups=("penicillin", "beta-lactam"), aliases=("amoxycillin",)),
    _d("amoxicillin/clavulanate", "penicillin", 250, 1000, ingredients=("amoxicillin", "clavulanate"),
       groups=("penicillin", "beta-lactam"),
       aliases=("amoxicillin-clavulanate", "amoxicillin clavulanate", "co-amoxiclav", "augmentin")),
    _d("ceftriaxone", "cephalosporin", 1000, 2000, groups=("cephalosporin", "beta-lactam")),
    _d("clarithromycin", "macrolide", 250, 500, groups=("macrolide",)),
    _d("azithromycin", "macrolide", 250, 500, groups=("macrolide",)),
    # other
    _d("omeprazole", "ppi", 10, 40),
    _d("sertraline", "ssri", 25, 200, groups=("ssri",)),
)

DRUGS: dict[str, Drug] = {d.key: d for d in _DRUG_LIST}

# No drug-drug interaction pairs: DESIGN.md C10 keeps interactions out of scope (no licensed drug database).

ALLERGY_ALIASES: dict[str, str] = {
    "penicillins": "penicillin",
    "pcn": "penicillin",
    "เพนิซิลลิน": "penicillin",
    "เพนนิซิลลิน": "penicillin",
    "beta lactam": "beta-lactam",
    "beta-lactams": "beta-lactam",
    "cephalosporins": "cephalosporin",
    "nsaids": "nsaid",
    "sulfa": "sulfonamide",
    "แอสไพริน": "aspirin",
}

DOSE_UNITS_TO_MG: dict[str, float] = {"mg": 1.0, "g": 1000.0, "gm": 1000.0, "mcg": 0.001, "ug": 0.001, "µg": 0.001}
