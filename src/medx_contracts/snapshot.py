"""Snapshot: the patient's items whose availability time <= assessment time (proposal 3.2.2 step 1)."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import Field, TypeAdapter, model_validator

from .common import Contract, DataPolicy, Timestamp, TypeName, most_restrictive, stable_hash
from .data import PatientDataItem

_item_list = TypeAdapter(list[PatientDataItem])


class Snapshot(Contract):
    patient_id: str = Field(min_length=1)
    encounter_id: str | None = Field(
        default=None, description="The visit being assessed. Items may come from earlier visits of the same patient."
    )
    assessment_time: Timestamp
    items: list[PatientDataItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Snapshot:
        ids = [i.item_id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate item_id in snapshot")
        for item in self.items:
            if item.patient_id != self.patient_id:
                raise ValueError(f"item {item.item_id} belongs to patient {item.patient_id}, not {self.patient_id}")
            if item.available_at > self.assessment_time:
                raise ValueError(
                    f"item {item.item_id} is available at {item.available_at}, after assessment time "
                    f"{self.assessment_time} (time leakage)"
                )
        return self

    @property
    def item_ids(self) -> set[str]:
        return {i.item_id for i in self.items}

    @property
    def types(self) -> set[TypeName]:
        return {TypeName(i.data_type) for i in self.items}

    @property
    def data_policy(self) -> DataPolicy:
        return most_restrictive({i.data_policy for i in self.items}) if self.items else DataPolicy.EXTERNAL_ALLOWED

    def of_type(self, data_type: TypeName) -> list:
        return [i for i in self.items if i.data_type == data_type]

    def content_hash(self) -> str:
        """Same items + same assessment instant -> same hash, regardless of item order or timezone offset."""
        items = sorted(_item_list.dump_python(self.items, mode="python"), key=lambda d: d["item_id"])
        return stable_hash(
            {
                "patient_id": self.patient_id,
                "encounter_id": self.encounter_id,
                "assessment_time": self.assessment_time,
                "items": items,
            }
        )


def build_snapshot(
    items: Iterable[PatientDataItem],
    patient_id: str,
    assessment_time,
    encounter_id: str | None = None,
) -> Snapshot:
    """Select this patient's items available at the assessment time (proposal 3.2.2 step 1).

    encounter_id names the visit being assessed. Items from earlier visits (e.g. a prior
    medication list) are kept with their own encounter_id, because the Snapshot is defined
    by patient and time, not by visit.
    """
    chosen = [i for i in items if i.patient_id == patient_id and i.available_at <= assessment_time]
    return Snapshot(
        patient_id=patient_id,
        encounter_id=encounter_id,
        assessment_time=assessment_time,
        items=chosen,
    )
