"""Local TMT product selection and FEST screening wire types."""

from typing import Literal

from pydantic import Field, model_validator

from .common import Contract, MedicationEntry

MAX_SCREEN_ROWS = 100


class TMTProduct(Contract):
    tpu: str
    label: str
    trade_name: str
    generic_name: str
    strength: str
    form: str
    composition_status: str


class TMTProductMatches(Contract):
    tmt_release: str
    products: list[TMTProduct]


class ScreeningReference(Contract):
    title: str | None
    url: str | None


class FestClassificationSupport(Contract):
    total: int
    matches: list[tuple[str | None, str | None]]


class FestIngredientMatch(Contract):
    route: Literal["oral"] = "oral"
    mapping_version: str
    references: list[ScreeningReference]
    summary_en: str | None = None
    summary_th: str | None = None
    classification_support: FestClassificationSupport | None = None


class FestInteraction(Contract):
    rule_id: str
    relevance: str
    consequence: str | None
    condition: str | None
    mechanism: str | None
    source_basis: str | None
    updated: str | None
    references: list[ScreeningReference]
    matched_atcs: tuple[list[str], list[str]]
    ingredient_route_match: FestIngredientMatch | None = None


class FestScreeningRow(Contract):
    row_id: str = Field(min_length=1, max_length=256)
    medication: MedicationEntry
    source_id: str | None = None


class MedicationScreeningRequest(Contract):
    rows: list[FestScreeningRow] = Field(max_length=MAX_SCREEN_ROWS)

    @model_validator(mode="after")
    def _distinct_rows(self) -> "MedicationScreeningRequest":
        if len({row.row_id for row in self.rows}) != len(self.rows):
            raise ValueError("Medication screening row IDs must be distinct")
        return self


class DDInterInteraction(Contract):
    drug_ids: tuple[str, str]
    drug_names: tuple[str, str]
    severity: str


class DDInterPair(Contract):
    source: Literal["DDInter 2.0 public CSV"] = "DDInter 2.0 public CSV"
    status: Literal["potential", "lookup_complete", "partial", "unassessed"]
    interactions: list[DDInterInteraction]
    unmapped_substances: tuple[list[str], list[str]]
    reasons: list[str]


class ScreenedMedicationPair(Contract):
    fest_status: Literal["potential", "lookup_complete", "partial", "unassessed"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="FEST coverage when a DDInter index is also configured.",
    )
    ddinter: DDInterPair | None = Field(default=None, exclude_if=lambda value: value is None)
    row_ids: tuple[str, str]
    status: Literal["potential", "lookup_complete", "partial", "unassessed"] = Field(
        description="Coverage across the configured interaction sources.",
    )
    reasons: list[str]
    interactions: list[FestInteraction]
    shared_substances: dict[str, str] = Field(description="Shared TMT SUBS codes and names.")
    duplicate_status: Literal["potential", "lookup_complete", "unassessed"]


class FestScreeningReport(Contract):
    ddinter_release: str | None = Field(default=None, exclude_if=lambda value: value is None)
    ddinter_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)
    tmt_release: str
    fest_release: str | None
    fest_sha256: str | None
    mapping_version: str | None
    mapping_sha256: str | None
    ingredient_mapping_version: str | None
    rows: list[FestScreeningRow]
    pairs: list[ScreenedMedicationPair]
    unavailable_reason: str | None = None
