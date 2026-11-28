"""Read-only TMT identity matching for MedRec-style ingredient comparisons."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from medx_contracts.common import CodeSystem, MedicationEntry
from medx_contracts.medication_screening import TMTProduct

_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
_THAI_UNITS = {
    "มิลลิกรัม": "mg", "มก": "mg", "มิลลิลิตร": "ml", "มล": "ml",
    "ไมโครกรัม": "mcg", "มคก": "mcg", "กรัม": "g",
}
_UNIT = re.compile(r"(?<=\d)\s*(" + "|".join(_THAI_UNITS) + r")\.?(?!\w)")
_QUANTITY = re.compile(
    r"(?<![\d.])\d+(?:\.\d+)?\s*(?:%|(?:mcg|mg|kg|g|mmol|meq|units?|iu)"
    r"(?:\s*/\s*(?:\d+(?:\.\d+)?\s*)?(?:ml|l|mcg|mg|kg|g|doses?|actuations?|sprays?|h|hr|hours?))?)(?!\w)"
)
_FORM_ALIASES = {
    "ยาเม็ด": "tablet", "เม็ด": "tablet", "tablets": "tablet", "แคปซูล": "capsule", "capsules": "capsule",
    "hard capsule": "capsule, hard", "hard capsules": "capsule, hard",
    "soft capsule": "capsule, soft", "soft capsules": "capsule, soft",
    "film coated tablet": "film-coated tablet", "eyedrops": "eye drops", "ยาหยอดตา": "eye drops",
}
_FORM_FAMILIES = {
    "tablet": {"tablet", "coated tablet", "film-coated tablet"},
    "capsule": {"capsule", "capsule, hard", "capsule, soft"},
    "eye drops": {"eye drops", "eye drops, solution", "eye drops, suspension"},
}
# Python's \w splits Thai words at combining vowels and tone marks, so they are listed explicitly.
_PIECES = re.compile(r"\d+(?:\.\d+)?|(?:[^\W\d_]|[̀-ͯัิ-ฺ็-๎])+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_SEARCH_LIMIT = 20
# Search-only names that the release does not print. They help staff find a product and never decide identity.
# Sources: Thai FDA (dis.fda.moph.go.th, ndi.fda.moph.go.th) and Mahidol Pharmacy, as collected for the TMT lookup
# prototype in Nov 2026.
_GENERIC_ALIASES = {
    "paracetamol": ("พาราเซตามอล", "acetaminophen"),
    "ibuprofen": ("ไอบูโพรเฟน",),
    "amoxicillin": ("อะม็อกซิซิลลิน", "อะม็อกซี่ซิลลิน"),
    "amoxicillin trihydrate": ("อะม็อกซิซิลลิน", "อะม็อกซี่ซิลลิน"),
    "metformin hydrochloride": ("เมทฟอร์มิน",),
    "omeprazole": ("โอเมพราโซล",),
    "aspirin": ("แอสไพริน",),
    "diclofenac sodium": ("ไดโคลฟีแน็ก",),
    "diclofenac potassium": ("ไดโคลฟีแน็ก",),
    "naproxen": ("นาพร็อกเซน",),
}
_TRADE_ALIASES = {"466030": ("ไทลินอล 500",), "858988": ("ไทลินอล 8 ชั่วโมง",)}


def _tokens(text: str) -> list[str]:
    return [_FORM_ALIASES.get(token, token) for token in _PIECES.findall(text)]


def _aliases(tpu: str, generic_name: str) -> tuple[str, ...]:
    found = {alias for part in name_key(generic_name).split(" + ") for alias in _GENERIC_ALIASES.get(part, ())}
    return tuple(sorted(found)) + _TRADE_ALIASES.get(tpu, ())


@dataclass(frozen=True)
class _SearchEntry:
    trade: str
    generic: str
    aliases: tuple[str, ...]
    single: bool
    name_words: frozenset[str]
    words: frozenset[str]
    quantities: tuple[str, ...]


def name_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _query_text(text: str) -> str:
    text = _UNIT.sub(lambda match: " " + _THAI_UNITS[match[1]], name_key(text).translate(_THAI_DIGITS))
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    return re.sub(r"(?<=\d)\s*(?:μg|ug)(?!\w)", " mcg", text)


def _strength_key(text: str) -> str:
    return "".join(_query_text(text).split())


def _quantities(text: str) -> tuple[str, ...]:
    return tuple("".join(match.split()) for match in _QUANTITY.findall(text))


def _matches_form(observed: str, catalogue: str) -> bool:
    key = name_key(observed)
    key = _FORM_ALIASES.get(key, key)
    return name_key(catalogue) in _FORM_FAMILIES.get(key, {key})


@dataclass(frozen=True)
class Product:
    tpu: str
    gpu: str | None
    label: str
    trade_name: str
    generic_name: str
    strength: str
    form: str
    coverage: str
    substances: tuple[tuple[str, str], ...]

    def names(self) -> set[str]:
        return {name_key(name) for name in (self.label, self.trade_name, self.generic_name) if name.strip()}

    def matches(self, names: set[str], strength: str | None, form: str | None) -> bool:
        exact = self.names() | {self.tpu}
        generic = name_key(self.generic_name)
        # MedRec accepts a truncated generic ending only alongside independent exact name evidence.
        aliases = {generic[:-1]} if len(generic) >= 8 and generic.isascii() and generic.isalpha() and (
            generic.endswith("e")
        ) else set()
        return bool(names & exact) and names <= exact | aliases and (
            not strength or _strength_key(strength) == _strength_key(self.strength)
        ) and (not form or _matches_form(form, self.form))

    def option(self) -> TMTProduct:
        return TMTProduct(tpu=self.tpu, label=self.label, trade_name=self.trade_name,
                          generic_name=self.generic_name, strength=self.strength, form=self.form,
                          composition_status=self.coverage)


@dataclass(frozen=True)
class Identity:
    substances: tuple[tuple[str, str], ...] = ()
    gpu: str | None = None
    reason: str | None = None


class Catalogue:
    """An immutable view over one active release. Name matches only establish shared facts."""

    def __init__(self, contents: bytes) -> None:
        data = json.loads(contents)
        self.release = data["release"]
        if data.get("schema") != 1 or not re.fullmatch(r"TMTRF[0-9]{8}", self.release):
            raise ValueError("Unsupported TMT catalogue format")
        self.fingerprint = hashlib.sha256(contents).hexdigest()
        self.source_sha256: dict[str, str] = data.get("source_sha256", {})
        self._by_code: dict[str, Product] = {}
        self._by_name: dict[str, set[str]] = defaultdict(set)
        self._substances: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self._search: dict[str, _SearchEntry] = {}
        for row in data["products"]:
            product = Product(**{**row, "substances": tuple(tuple(part) for part in row["substances"])})
            if not product.tpu.isascii() or not product.tpu.isdecimal() or product.tpu in self._by_code:
                raise ValueError("Invalid or duplicate TPU code in TMT catalogue")
            if (product.coverage == "complete") != bool(product.substances):
                raise ValueError("TMT catalogue has inconsistent substance coverage")
            substance_ids = set()
            self._by_code[product.tpu] = product
            self._search[product.tpu] = self._search_entry(product)
            for name in product.names():
                self._by_name[name].add(product.tpu)
            for code, name in product.substances:
                if not code.isascii() or not code.isdecimal() or code in substance_ids or not name.strip():
                    raise ValueError("Invalid or duplicate substance ID in TMT composition")
                substance_ids.add(code)
                self._substances[name_key(name)].add((code, name))
        if not self._by_code:
            raise ValueError("Empty TMT catalogue")

    @property
    def product_codes(self) -> frozenset[str]:
        return frozenset(self._by_code)

    @staticmethod
    def _search_entry(product: Product) -> _SearchEntry:
        def key(text: str) -> str:
            return " ".join(_tokens(_query_text(text)))

        trade, generic = key(product.trade_name), key(product.generic_name)
        aliases = tuple(key(alias) for alias in _aliases(product.tpu, product.generic_name))
        name_words = frozenset(word for name in (trade, generic, *aliases) for word in name.split())
        strength = _query_text(product.strength)
        words = name_words | {*_tokens(_query_text(f"{product.label} {product.form}"))} | {
            token for token in _tokens(strength) if _NUMBER.fullmatch(token)
        }
        return _SearchEntry(trade, generic, aliases, "+" not in product.generic_name, name_words, frozenset(words), _quantities(strength))

    def search(
        self, query: str, *, strength: str | None = None, form: str | None = None, limit: int = _SEARCH_LIMIT,
    ) -> list[TMTProduct]:
        """Rank type-ahead candidates by code, name, alias and label. Leave selection to staff.

        Every word must match a whole word of the product, except the last one, which may be the start of a word
        so results appear while staff are still typing. A strength with units must match the label exactly.
        """
        needle = _query_text(query).strip()
        code = self._by_code.get(needle)
        if code is not None:
            return [code.option()] if code.matches({needle}, strength, form) else []
        quantities = _quantities(needle)
        words = _tokens(_QUANTITY.sub(" ", needle))
        if not words and not quantities:
            return []
        phrase = " ".join(words)
        prefix = words[-1] if words and not _NUMBER.fullmatch(words[-1]) else None
        ranked = []
        for tpu, entry in self._search.items():
            if quantities and quantities != entry.quantities:
                continue
            exact = all(word in entry.words for word in words)
            if not exact and not (
                prefix and all(word in entry.words for word in words[:-1])
                and any(word.startswith(prefix) for word in entry.words)
            ):
                continue
            item = self._by_code[tpu]
            if (strength and _strength_key(strength) != _strength_key(item.strength)) or (
                form and not _matches_form(form, item.form)
            ):
                continue
            # A typed trade name first, then single-ingredient products named by their generic name or alias,
            # then products whose trade name starts with the text, then any other name that does.
            score = (
                16 * (phrase == entry.trade) + 8 * (entry.single and (phrase == entry.generic or phrase in entry.aliases))
                + 4 * entry.trade.startswith(phrase)
                + 2 * any(name.startswith(phrase) for name in (entry.generic, *entry.aliases)) + exact
            ) if phrase else 0
            ranked.append((-score, len(entry.trade), item.label, tpu))
        return [self._by_code[tpu].option() for *_, tpu in sorted(ranked)[:limit]]

    def _consensus(self, ids: set[str]) -> Identity:
        if not ids:
            return Identity(reason="No exact active TMT product matches the recorded name.")
        products = [self._by_code[code] for code in sorted(ids)]
        incomplete = {product.coverage for product in products if product.coverage != "complete"}
        if incomplete:
            reasons = ", ".join(reason.replace("_", " ") for reason in sorted(incomplete))
            return Identity(reason=f"TMT composition needs review ({reasons}).")
        signatures = {tuple(sorted(code for code, _ in product.substances)) for product in products}
        if len(signatures) != 1:
            return Identity(reason="Active TMT products with this name have different compositions.")
        gpus = {product.gpu for product in products}
        return Identity(products[0].substances, gpus.pop() if len(gpus) == 1 else None)

    def resolve(self, entry: MedicationEntry) -> Identity:
        documented = {name_key(name) for name in (entry.name, entry.generic_name) if name and name.strip()}
        if entry.code_system is CodeSystem.TMT:
            product = self._by_code.get(entry.code or "")
            if product is None:
                return Identity(reason="The selected TPU is missing from the active TMT release.")
            if entry.tmt_release is not None and entry.tmt_release != self.release:
                return Identity(reason="The selected TPU belongs to a different TMT release.")
            if not product.matches(documented, entry.label_strength, entry.dosage_form):
                return Identity(reason="The recorded name or formulation does not match the selected TPU.")
            return self._consensus({product.tpu})
        if not documented:
            return Identity(reason="No product name was supplied.")
        codes = set.union(*(self._by_name.get(name, set()) for name in documented))
        matches = {
            code for code in codes if self._by_code[code].matches(documented, entry.label_strength, entry.dosage_form)
        }
        return self._consensus(matches)

    def selected(self, entry: MedicationEntry) -> Product | None:
        """FEST requires a current, explicitly selected formulation and a corroborating label."""
        if entry.code_system is not CodeSystem.TMT or entry.tmt_release != self.release or not entry.code:
            return None
        item = self._by_code.get(entry.code)
        names = {name_key(name) for name in (entry.name, entry.generic_name) if name and name.strip()}
        return item if item and item.matches(names, entry.label_strength, entry.dosage_form) else None

    def recognizes_allergy(self, text: str) -> bool:
        key = name_key(text)
        return key in self._substances or key in self._by_name

    def allergy(self, text: str) -> Identity:
        key = name_key(text)
        direct = self._substances.get(key, set())
        products = self._by_name.get(key, set())
        if not products and len(direct) == 1:
            return Identity(tuple(direct))
        identified = self._consensus(products)
        if direct and (len(direct) != 1 or set(identified.substances) != direct):
            return Identity(reason="TMT terms disagree on the allergy composition.")
        return identified
