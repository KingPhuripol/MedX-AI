"""Managed compile scheduling against the real PostgreSQL queue, using synthetic data."""

from datetime import timedelta

from sqlalchemy import select

from medx_backend import models, store
from medx_backend.runtime import jobs

from .conftest import login
from .test_managed_workflow import new_visit
from .test_runtime import base, intake, make_runtime, new_patient, post


def test_allergy_fanout_claim_order_and_retry_identity(client):
    doctor = login(client, "doctor-demo")
    patient_id = new_patient(client, doctor, encounter_id="current")
    sessions = client.app.state.sessionmaker

    async def exercise():
        now = store.now()
        async with sessions() as session, session.begin():
            await store.lock_patient(session, patient_id)
            actor = await session.scalar(select(models.User.user_id).where(models.User.username == "doctor-demo"))
            session.add_all([
                models.Encounter(
                    encounter_id=visit, patient_id=patient_id, opened_by=actor, opened_at=now,
                    retired_at=None if visit == "current" else now,
                )
                for visit in ("current", "pending", "historical")
            ])
            await session.flush()
            for visit in ("current", "pending", "historical"):
                order = store.ITEM.validate_python(base(
                    patient_id, f"order-{visit}", "MedicationList", encounter_id=visit,
                    available_at=now.isoformat(),
                    list_kind="new_order", entries=[{"name": "synthetic medication"}],
                ))
                row = await store.add_item_row(session, order, request_hash="order", author_id=actor, created_at=now)
                if visit == "pending":
                    # No projected work yet. A committed failed attempt still requires follow-up.
                    [attempt] = await jobs.enqueue_for_item(session, order, seq=row.seq, created_at=now)
                    attempt.status, attempt.error, attempt.finished_at = jobs.FAILED, "synthetic failure", now
            allergy = store.ITEM.validate_python(base(
                patient_id, "new-allergy", "AllergyHistory", encounter_id="current",
                status="present", allergens=["synthetic allergen"],
            ))
            row = await store.add_item_row(session, allergy, request_hash="allergy", author_id=actor, created_at=now)
            primary, secondary = await jobs.enqueue_for_item(session, allergy, seq=row.seq, created_at=now)
            assert [primary.managed_encounter_id, secondary.managed_encounter_id] == ["current", "pending"]
            assert primary.cutoff == secondary.cutoff == now > allergy.available_at
            snapshot = await jobs.build_snapshot(session, patient_id, "current", primary.cutoff, primary.trigger_seq)
            assert {"order-current", allergy.item_id} <= {item.item_id for item in snapshot.items}

        first = await jobs._claim(sessions)
        assert first is not None and first.graph_id == primary.graph_id
        assert await jobs._claim(sessions) is None  # The same-sequence fan-out waits behind the claimed job.

        async with sessions() as session, session.begin():
            await store.lock_patient(session, patient_id)
            original = await session.get(models.CompileJob, primary.id)
            original.status, original.error = jobs.FAILED, "synthetic failure"
            retry = jobs.enqueue_retry(session, original, created_at=now + timedelta(seconds=1))
            await session.flush()
            assert (retry.run_number, retry.cutoff, retry.trigger_seq) == (2, original.cutoff, original.trigger_seq)
            assert retry.graph_id != original.graph_id
            assert (await jobs.job_for_item(session, allergy.item_id)).graph_id == original.graph_id
            assert not await jobs.is_current_attempt(session, original.graph_id)
            assert await jobs.is_current_attempt(session, retry.graph_id)
            assert await jobs.is_current_attempt(session, secondary.graph_id)

        next_claim = await jobs._claim(sessions)
        assert next_claim is not None and next_claim.graph_id == secondary.graph_id

        async with sessions() as session, session.begin():
            async def save(visit, item_id, data_type, **fields):
                item = store.ITEM.validate_python(base(
                    patient_id, item_id, data_type, encounter_id=visit, **fields,
                ))
                return item, await store.add_item_row(
                    session, item, request_hash=item_id, author_id=actor, created_at=now,
                )

            # A backdated prior list changes active orders in both visits until one has a reviewed list.
            fields = {"list_kind": "prior", "entries": [{"name": "synthetic home medication"}]}
            prior, row = await save("pending", "first-prior", "MedicationList", **fields)
            refreshed = await jobs.enqueue_for_item(session, prior, seq=row.seq, created_at=now)
            assert [job.managed_encounter_id for job in refreshed] == ["current", "pending"]
            assert all(job.cutoff == now for job in refreshed)
            await save("current", "reviewed-home", "HomeMedicationReview", entries=[], available_at=now.isoformat())
            prior, row = await save(None, "second-prior", "MedicationList", **fields)
            [refreshed] = await jobs.enqueue_for_item(session, prior, seq=row.seq, created_at=now)
            assert refreshed.managed_encounter_id == "pending"

            text_fields = {"language": "en", "text": "Synthetic clinical intake."}
            intake, row = await save("current", "chief", "ClinicalText", kind="chief_complaint", **text_fields)
            previous, first_screen = await jobs.enqueue_for_item(session, intake, seq=row.seq, created_at=now)
            assert previous.cutoff == now > intake.available_at
            assert first_screen.stage == "t3" and first_screen.cutoff == now
            snapshot = await jobs.build_snapshot(
                session, patient_id, "current", previous.cutoff, previous.trigger_seq,
            )
            assert {"reviewed-home", intake.item_id} <= {item.item_id for item in snapshot.items}
            note, row = await save("current", "clinical-note", "ClinicalText", kind="clinical_note", **text_fields)
            replacement, pharmacy = await jobs.enqueue_for_item(session, note, seq=row.seq, created_at=now)
            assert replacement.stage == previous.stage == "t1"
            assert pharmacy.stage == "t3" and pharmacy.cutoff == now
            assert not await jobs.is_current_attempt(session, previous.graph_id)
            assert await jobs.is_current_attempt(session, replacement.graph_id)

    client.portal.call(exercise)


def test_managed_t1_clinical_note_replaces_waiting_notification(client, db_rows):
    nurse = login(client, "nurse-demo")
    patient_id, encounter_id = new_visit(client, nurse)
    original = post(client, nurse, intake(patient_id) | {"encounter_id": encounter_id})
    latest = post(client, nurse, base(
        patient_id, "follow-up-note", "ClinicalText", encounter_id=encounter_id,
        kind="clinical_note", text="Synthetic follow-up note.",
    ))
    assert latest and latest != original

    client.portal.call(make_runtime(client).drain)

    events = db_rows("SELECT graph_id FROM events WHERE patient_id = $1 AND type = 'checkpoint_waiting'", patient_id)
    assert events == [{"graph_id": latest}]
