"""Patients, their data items, file upload and download (S1-R60, S1-R62), and the work queue."""

import asyncio
import hashlib
import logging
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, File, Path, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from medx_contracts import (
    AllergyHistory,
    ClinicalText,
    EncounterDiagnosis,
    FileRef,
    HomeMedicationReview,
    LabSeries,
    MedicationList,
    MedicationListKind,
    NewDataItem,
    PatientDataItem,
    SourceKind,
    StaffRole,
    TypeName,
)
from medx_contracts.api import CheckpointStatus, ItemCreated, Patient, PatientCreate, QueueEntry, Stage
from medx_contracts.common import DataPolicy, Timestamp, stable_hash
from medx_contracts.graph import GraphStatus
from medx_contracts.outputs import AlertSeverity
from medx_contracts.workflow import WorkStatus
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import checkpoints, events, models, permissions, storage, store, workflow
from ..compile_trigger import fire
from ..db import get_session
from ..deps import current_principal, require
from ..errors import COMMON, ApiError, not_found, responses
from ..permissions import Action, Principal
from ..runtime import jobs

router = APIRouter(tags=["patients"])
log = logging.getLogger("medx_backend.files")

LIVE_SOURCES = {SourceKind.STAFF_ENTRY, SourceKind.VOICE_AGENT}
"""Entered now, so the server sets available_at to its receipt time (C5)."""

STAGE_OF_ROLE = {StaffRole.NURSE: Stage.T1_NURSE, StaffRole.DOCTOR: Stage.T2_DOCTOR, StaffRole.PHARMACIST: Stage.T3_PHARMACIST}
NEXT_STAGE = {Stage.T1_NURSE: Stage.T2_DOCTOR, Stage.T2_DOCTOR: Stage.T3_PHARMACIST, Stage.T3_PHARMACIST: Stage.DONE}

_CHUNK = 1024 * 1024
FILE_MAX_AGE = 3600
"""Seconds a browser may reuse a downloaded file. The bytes never change for a given sha256."""

_reader = require(Action.READ_PATIENT)


def patient_out(row: models.Patient) -> Patient:
    return Patient(
        patient_id=row.patient_id,
        display_name=row.display_name,
        sex=row.sex,
        age_years=row.age_years,
        encounter_id=row.encounter_id,
        synthetic=row.synthetic,
        created_at=row.created_at,
    )


# ---------------------------------------------------------------- patients


@router.post("/patients", response_model=Patient, status_code=201, responses=COMMON)
async def create_patient(
    body: PatientCreate,
    user: models.User = Depends(require(Action.CREATE_PATIENT)),
    session: AsyncSession = Depends(get_session),
):
    row = models.Patient(
        patient_id=f"p-{uuid4().hex[:12]}",
        display_name=body.display_name,
        sex=str(body.sex),
        age_years=body.age_years,
        encounter_id=body.encounter_id,
        # The contract's label: every patient is synthetic or de-identified until a hospital data agreement
        # exists. It says nothing about where voice audio may go: that is the internal `external_speech_ok`
        # flag, false here, set only by the seed and `python -m medx_backend.admin allow-external-speech`.
        synthetic=True,
        external_speech_ok=False,
        created_at=store.now(),
        created_by=user.user_id,
    )
    session.add(row)
    store.audit(session, actor_id=user.user_id, action="patient_created", patient_id=row.patient_id)
    await session.commit()
    return patient_out(row)


@router.get("/patients/{patient_id}", response_model=Patient, responses=COMMON)
async def get_patient(
    patient_id: str, _: models.User = Depends(_reader), session: AsyncSession = Depends(get_session)
):
    return patient_out(await store.get_patient(session, patient_id))


@router.get(
    "/patients/{patient_id}/timeline",
    response_model=list[PatientDataItem],
    responses=COMMON,
    summary="All data items, ordered by available_at",
    description="Experiment ConfirmedResults (decisions on Regenerate / Ablation graphs) are not live data and are "
    "left out; read them with the experiment graph's checkpoint.",
)
async def timeline(
    patient_id: str,
    until: Timestamp | None = Query(default=None),
    _: models.User = Depends(_reader),
    session: AsyncSession = Depends(get_session),
):
    await store.get_patient(session, patient_id)
    q = select(models.DataItem).where(models.DataItem.patient_id == patient_id, store.live_items())
    if until is not None:
        q = q.where(models.DataItem.available_at <= until)
    rows = await session.scalars(q.order_by(models.DataItem.available_at, models.DataItem.item_id))
    return [store.load_item(r) for r in rows]


# ---------------------------------------------------------------- data items


async def owned_file(session: AsyncSession, patient_id: str, ref: FileRef) -> models.StoredFile | None:
    """The stored file a FileRef points to, if it is an upload of this patient with the same sha256; else None.

    The one ownership check for files: items that reference a file, and the runtime's S3 FileResolver
    before the Model Gateway reads image bytes (medx_backend.runtime.gateway)."""
    row = await session.get(models.StoredFile, ref.uri)
    if row is None or row.patient_id != patient_id or row.sha256 != ref.sha256:
        return None
    return row


async def _check_file(session: AsyncSession, item: Any) -> None:
    """The file is this patient's upload, and the item's data policy is no looser than any earlier item's
    for the same file: a `local_only` image can't be re-posted as `external_allowed` to send it out
    (Decision 12). Runs under the patient's write lock, so two posts can't race past it."""
    ref: FileRef | None = getattr(item, "file", None)
    if ref is None:
        return
    if await owned_file(session, item.patient_id, ref) is None:
        raise ApiError(
            422, "file must be uploaded first with POST /patients/{id}/files; use the FileRef it returns", "unknown_file"
        )
    if item.data_policy is DataPolicy.LOCAL_ONLY:
        return
    stricter = await session.scalar(
        select(models.DataItem.item_id).where(
            models.DataItem.patient_id == item.patient_id,
            models.DataItem.data_policy == DataPolicy.LOCAL_ONLY.value,
            models.DataItem.payload["file"]["uri"].astext == ref.uri,
        ).limit(1)
    )
    if stricter is not None:
        raise ApiError(
            422, f"this file is already in local_only item {stricter!r}; an item with it must be local_only too",
            "file_policy_downgrade",
        )


async def _check_supersession(session: AsyncSession, item: MedicationList) -> None:
    """Validate the predecessor while the writer holds this patient's lock."""
    target = await session.get(models.DataItem, item.supersedes_item_id)
    if (
        target is None
        or target.patient_id != item.patient_id
        or target.encounter_id != item.encounter_id
        or target.data_type != TypeName.MEDICATION_LIST
        or target.payload.get("list_kind") != MedicationListKind.NEW_ORDER
        or target.available_at > item.available_at
    ):
        raise ApiError(422, "the replaced item must be an earlier new order in this encounter", "invalid_order_target")
    d = models.DataItem
    replacement = await session.scalar(
        select(d.item_id).where(
            d.patient_id == item.patient_id, d.encounter_id == item.encounter_id,
            d.data_type == TypeName.MEDICATION_LIST, d.payload["supersedes_item_id"].astext == target.item_id,
        ).limit(1)
    )
    if replacement is not None:
        raise ApiError(409, "this order list has already been replaced", "order_already_replaced")


@router.post(
    "/patients/{patient_id}/items",
    response_model=ItemCreated,
    status_code=201,
    summary="Add a data item; may trigger a new graph version",
    responses=responses(401, 403, 404, 409, 422),
)
async def add_item(
    patient_id: str,
    body: NewDataItem,
    request: Request,
    actor: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
    expected_latest_item_id: str | None = Query(default=None, max_length=128),
    use_server_lab_report_time: bool = Query(default=False),
):
    """Staff post staff_entry items (admins also import dataset items). Which caller may post which source
    is in medx_backend.permissions. The Voice Agent's ClinicalText is not posted here: it is saved with
    its session's finalize (POST /internal/voice/sessions/{id}/finalize), and here it gets 422
    `use_voice_finalize`.

    A new item that starts a stage (medx_graph.select_stage) saves a compile job in the same transaction
    as the item and its `item_added` event, then wakes the runtime (medx_backend.compile_trigger).
    `graph_id` is the id the compiled graph will get; it appears with a `graph_compiled` event once
    the runtime has compiled it (or never, if the compile fails). It is null when the item starts no
    stage, e.g. a note or an earlier visit's medication list."""
    if body.patient_id != patient_id:
        raise ApiError(422, f"item is for patient {body.patient_id!r}, but was posted to {patient_id!r}", "wrong_patient")
    permissions.check_item(actor, body)  # before the lookup, so a caller can't probe which patients exist
    if body.source.kind is SourceKind.VOICE_AGENT:
        # One path only, so a saved intake can't be left on a failed session (api/voice.py).
        raise ApiError(422, "voice_agent items are saved with POST /internal/voice/sessions/{id}/finalize",
                       "use_voice_finalize")
    if isinstance(body, ClinicalText) and (not body.text or "\x00" in body.text or len(body.text) > 20000):
        # Checked here, not on the type, so texts stored before contract 1.15.0 still load.
        raise ApiError(422, "Text must be 1 to 20000 characters with no NUL character.", "bad_text")
    if use_server_lab_report_time and (not isinstance(body, LabSeries) or body.source.kind != SourceKind.STAFF_ENTRY):
        raise ApiError(422, "Server report time is available for staff-entered lab results.", "invalid_report_time")
    if isinstance(body, EncounterDiagnosis):
        # The server owns the author, so a retry that echoes it back hashes the same as the first post.
        body = body.model_copy(update={"recorded_by": actor.user_id})
    request_hash = stable_hash(body)
    if use_server_lab_report_time:
        request_hash = stable_hash({"item": body, "use_server_lab_report_time": True})

    # Serialize replacement checks and re-posts with other writes to this patient.
    await store.lock_patient(session, patient_id)
    patient = await store.get_patient(session, patient_id)
    existing = await session.get(models.DataItem, body.item_id)
    if existing is not None:
        return await _repost(session, existing, request_hash)

    target = await session.get(models.Encounter, body.encounter_id) if body.encounter_id else None
    if target is not None and target.patient_id != patient_id:
        raise ApiError(422, "This encounter belongs to a different patient.", "wrong_encounter")
    if isinstance(body, EncounterDiagnosis) and target is None:
        # A diagnosis belongs to one managed encounter that exists. (Retired encounters are accepted,
        # like every other staff write there.)
        raise not_found("encounter", str(body.encounter_id))
    if body.source.kind == SourceKind.STAFF_ENTRY and target is None:
        e = models.Encounter
        if await session.scalar(select(e.encounter_id).where(e.patient_id == patient_id).limit(1)):
            raise ApiError(409, "Name a managed encounter for this patient.", "encounter_required")

    if expected_latest_item_id is not None:
        if target is None or not isinstance(body, (AllergyHistory, HomeMedicationReview)):
            raise ApiError(422, "The evidence check requires a managed medication assessment.", "invalid_evidence_check")
        record = models.DataItem
        latest_id = await session.scalar(
            select(record.item_id).where(
                record.patient_id == patient_id, record.encounter_id == target.encounter_id,
                record.data_type == body.data_type,
            ).order_by(record.available_at.desc(), record.item_id.desc()).limit(1)
        )
        if latest_id != (expected_latest_item_id or None):
            raise ApiError(409, "A newer medication assessment was saved. Load it before submitting.",
                           "stale_medication_evidence")

    # The patient's write lock before the time stamp, so seq order, available_at order and commit order agree.
    now = store.now()
    if isinstance(body, HomeMedicationReview):
        visit = body.encounter_id if body.encounter_id is not None else patient.encounter_id
        records = models.DataItem
        previous = await session.scalar(select(func.max(records.available_at)).where(
            records.patient_id == patient_id,
            records.encounter_id.is_not_distinct_from(visit),
            records.data_type == TypeName.HOME_MEDICATION_REVIEW,
        ))
        if previous is not None and previous >= now:
            now = previous + timedelta(microseconds=1)
    item = body
    if body.source.kind in LIVE_SOURCES:
        update: dict[str, Any] = {"available_at": now.isoformat()}
        if use_server_lab_report_time and isinstance(body, LabSeries):
            update["results"] = [result.model_dump(mode="json") | {"reported_at": now.isoformat()}
                                 for result in body.results]
        if body.source.kind is SourceKind.STAFF_ENTRY and body.encounter_id is None:
            update["encounter_id"] = patient.encounter_id
        if (
            body.source.kind is SourceKind.STAFF_ENTRY
            and body.data_type == TypeName.MEDICATION_LIST
            and body.list_kind is MedicationListKind.NEW_ORDER
        ):
            update["ordered_by"] = actor.user_id  # check_item allows new orders only from a doctor
        if isinstance(body, EncounterDiagnosis):
            update["recorded_by"] = actor.user_id  # check_item allows diagnoses only from a doctor
        # Re-validate after the server sets its fields, so every contract rule still holds.
        item = store.ITEM.validate_python(store.ITEM.dump_python(body, mode="json") | update)
    if isinstance(item, MedicationList) and item.supersedes_item_id is not None:
        await _check_supersession(session, item)
    hold = None
    if target is not None and isinstance(item, MedicationList) and item.list_kind == MedicationListKind.NEW_ORDER:
        if item.source.kind != SourceKind.STAFF_ENTRY:
            raise ApiError(422, "A managed prescription must be entered by a doctor.", "managed_order_requires_staff")
        hold = await workflow.check_order(session, target, actor, item)
    await _check_file(session, item)

    service = actor if isinstance(actor, models.ServiceAccount) else None
    row = await store.add_item_row(
        session, item, request_hash=request_hash, created_at=now,
        author_id=None if service else actor.user_id,
        author_service_id=service.service_id if service else None,
    )
    store.audit(
        session, actor_id=store.actor_id(actor), action="item_added", patient_id=patient_id, target_id=item.item_id,
        data_type=str(item.data_type), **store.actor_detail(actor),
    )
    try:
        await session.flush()  # the item first: a duplicate id fails here, and the job points to it
        if hold is not None:
            await workflow.record_action(
                session, target, actor.user_id, "order_revised", order_item_id=hold.order_item_id,
                replacement_item_id=item.item_id, related_action_id=hold.action_id,
            )
        scheduled = await jobs.enqueue_for_item(session, item, seq=row.seq, created_at=now)
        job = scheduled[0] if scheduled else None
        managed = {job.managed_encounter_id for job in scheduled if job.managed_encounter_id}
        if target is not None:
            managed.add(target.encounter_id)
        for encounter_id in sorted(managed):
            changed = await workflow.reconcile_encounter(session, encounter_id, emit=False)
            if not changed and target is not None and encounter_id == target.encounter_id:
                target.revision += 1
        await events.item_added(session, item)
        if managed:
            await events.workflow_updated(session, patient_id=patient_id)
        await session.commit()
    except IntegrityError as e:
        await session.rollback()
        # Someone else inserted the same id between our check and the insert.
        existing = await session.get(models.DataItem, body.item_id)
        if existing is None:
            raise
        return await _repost(session, existing, request_hash, cause=e)
    if job is not None:
        await fire(request.app.state.compile_trigger, patient_id, item.item_id)  # only a wake-up hint
    return ItemCreated(item_id=item.item_id, graph_id=job.graph_id if job else None)


async def _repost(
    session: AsyncSession, existing: models.DataItem, request_hash: str, cause: Exception | None = None
) -> ItemCreated:
    """C5: the same item again is a no-op; a different item with a used id is a conflict."""
    if existing.request_hash != request_hash:
        raise ApiError(409, f"item_id {existing.item_id!r} is already used by a different item", "id_conflict") from cause
    job = await jobs.job_for_item(session, existing.item_id)
    return ItemCreated(item_id=existing.item_id, graph_id=job.graph_id if job else None)


# ---------------------------------------------------------------- files


@router.post(
    "/patients/{patient_id}/files", response_model=FileRef, status_code=201, responses=responses(401, 403, 404, 413, 415)
)
async def upload_file(
    patient_id: str,
    request: Request,
    file: UploadFile = File(),
    user: models.User = Depends(require(Action.UPLOAD_FILE)),
    session: AsyncSession = Depends(get_session),
):
    """Images, DICOM, NIfTI, audio or plain bytes (storage.ALLOWED_TYPES), up to the size limit."""
    await store.get_patient(session, patient_id)
    content_type = storage.base_type(file.content_type)
    if (content_type or storage.DEFAULT_TYPE) not in storage.ALLOWED_TYPES:
        raise ApiError(415, f"content type {content_type!r} is not allowed for uploads", "unsupported_type")
    settings = request.app.state.settings
    limit = settings.max_upload_mb * 1024 * 1024

    digest, size = hashlib.sha256(), 0
    while chunk := await file.read(_CHUNK):
        size += len(chunk)
        if size > limit:
            raise ApiError(413, f"file is larger than {settings.max_upload_mb} MB", "too_large")
        digest.update(chunk)
    sha = digest.hexdigest()

    found = await session.scalar(
        select(models.StoredFile).where(models.StoredFile.patient_id == patient_id, models.StoredFile.sha256 == sha)
    )
    if found is not None:
        return _file_ref(found)

    key = f"patients/{patient_id}/{sha}"
    await file.seek(0)
    extra = {"ContentType": content_type} if content_type else {}
    await asyncio.to_thread(request.app.state.s3.upload_fileobj, file.file, settings.s3_bucket, key, ExtraArgs=extra)

    row = models.StoredFile(
        uri=f"s3://{settings.s3_bucket}/{key}",
        patient_id=patient_id,
        sha256=sha,
        content_type=content_type,
        size_bytes=size,
        uploaded_by=user.user_id,
        created_at=store.now(),
    )
    session.add(row)
    store.audit(session, actor_id=user.user_id, action="file_uploaded", patient_id=patient_id, target_id=row.uri)
    try:
        await session.commit()
    except IntegrityError:
        # The same bytes were uploaded concurrently; the object is identical, so use that row.
        await session.rollback()
        row = await session.scalar(
            select(models.StoredFile).where(models.StoredFile.patient_id == patient_id, models.StoredFile.sha256 == sha)
        )
    return _file_ref(row)


def _file_ref(row: models.StoredFile) -> FileRef:
    return FileRef(uri=row.uri, content_type=row.content_type, sha256=row.sha256, size_bytes=row.size_bytes)


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """RFC 9110 weak comparison against an If-None-Match list."""
    tags = [t.strip() for t in if_none_match.split(",")]
    return "*" in tags or etag in (t.removeprefix("W/") for t in tags)


async def _chunks(body) -> AsyncIterator[bytes]:
    try:
        while chunk := await asyncio.to_thread(body.read, _CHUNK):
            yield chunk
    finally:
        body.close()


@router.get(
    "/patients/{patient_id}/files/{sha256}",
    response_class=Response,
    responses={
        200: {
            "description": "The file's bytes.",
            "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
        },
        304: {"description": "Not modified (If-None-Match matched the ETag)."},
        **responses(401, 403, 404, 502),
    },
    summary="Download an uploaded file",
)
async def download_file(
    patient_id: str,
    request: Request,
    sha256: str = Path(pattern=r"^[0-9a-f]{64}$"),
    _: models.User = Depends(_reader),
    session: AsyncSession = Depends(get_session),
):
    """Stream a file from object storage through the backend. 404 unless this patient has it.

    The ETag is the sha256, so `If-None-Match` gets a 304 without touching storage.
    """
    row = await session.scalar(
        select(models.StoredFile).where(models.StoredFile.patient_id == patient_id, models.StoredFile.sha256 == sha256)
    )
    if row is None:
        raise not_found("file", sha256)
    await session.close()  # don't hold a DB connection while the bytes stream

    headers = {
        "ETag": f'"{row.sha256}"',
        "Cache-Control": f"private, max-age={FILE_MAX_AGE}",
        "X-Content-Type-Options": "nosniff",
    }
    if_none_match = request.headers.get("if-none-match")
    if if_none_match and _etag_matches(if_none_match, headers["ETag"]):
        return Response(status_code=304, headers=headers)

    bucket, key = storage.split_uri(row.uri)
    try:
        obj = await asyncio.to_thread(request.app.state.s3.get_object, Bucket=bucket, Key=key)
    except (BotoCoreError, ClientError) as e:
        # No patient id, URI or error text in logs (docs/security.md); the request id ties it to the request.
        code = e.response.get("Error", {}).get("Code", "?") if isinstance(e, ClientError) else "-"
        log.error("a stored file can't be read from storage (%s, %s)", type(e).__name__, code)
        raise ApiError(502, "the file is recorded but storage didn't return it", "storage_error") from e
    headers |= {"Content-Disposition": "inline", "Content-Length": str(obj["ContentLength"])}
    return StreamingResponse(_chunks(obj["Body"]), media_type=storage.served_type(row.content_type), headers=headers)


# ---------------------------------------------------------------- queue


@router.get("/queue", response_model=list[QueueEntry], responses=COMMON)
async def queue(
    role: StaffRole | None = Query(default=None, description="Defaults to the caller's role."),
    user: models.User = Depends(_reader),
    session: AsyncSession = Depends(get_session),
):
    """Patients and where each one is in the Front Door (proposal 3.5).

    A patient is in a reviewer's queue when a checkpoint for that role is waiting. Several can
    wait at once: a pending T1 review stays pending while T2 compiles (DESIGN.md C4). With nothing
    waiting, the patient is one stage after the last checkpoint decided in their current encounter
    (T1 if none yet). Admins see everyone, at their earliest waiting stage.

    `latest_graph_id` is the graph the entry is about: the graph of the waiting checkpoint shown,
    else the newest graph of the current encounter for that stage's reviewer (else the newest graph
    of the encounter). So a nurse still gets the T1 graph after T2 has started. "Newest" means
    compiled from the latest data (its compile job's trigger seq), not compiled last. Experiment
    graphs (Regenerate / Ablation) and their decisions are never in the queue and never move
    `updated_at`.
    """
    role = role or StaffRole(user.role)
    patients = (await session.scalars(select(models.Patient).order_by(models.Patient.created_at))).all()
    managed = set(await session.scalars(select(models.Encounter.encounter_id)))
    managed_work = defaultdict(list)
    managed_visible = user.role == StaffRole.ADMIN or role == user.role
    if managed_visible:
        work_role = None if role == StaffRole.ADMIN else role
        for work in await workflow.list_work_items(session, user, role=work_role):
            managed_work[work.encounter_id].append(work)

    waiting: dict[tuple[str, str | None], list] = defaultdict(list)
    for v in await checkpoints.views(session, status=CheckpointStatus.WAITING):
        waiting[(v.graph.patient_id, v.graph.encounter_id)].append(v.checkpoint)

    g, j = models.Graph, models.CompileJob
    # Live graphs per patient, oldest data first, without loading the graph and Snapshot JSON. A graph
    # without a job (the seed) counts as older than any compiled one.
    graphs: dict[tuple[str, str | None], list] = defaultdict(list)
    for r in await session.execute(
        select(g.patient_id, g.graph_id, g.encounter_id, g.reviewer_role, g.created_at)
        .outerjoin(j, j.graph_id == g.graph_id)
        .where(~g.experiment)
        .order_by(func.coalesce(j.trigger_seq, 0), g.created_at, g.graph_id)
    ):
        graphs[(r.patient_id, r.encounter_id)].append(r)
    # Decided checkpoints only matter for their reviewer role, which the ConfirmedResult records
    # (check_reviewer makes it the checkpoint's reviewer_role), so they aren't loaded in full.
    decided_roles: dict[tuple[str, str | None], set[StaffRole]] = defaultdict(set)
    for pid, encounter_id, reviewer in await session.execute(
        select(g.patient_id, g.encounter_id, models.DataItem.payload["actor_role"].astext)
        .join(models.CheckpointDecision, models.CheckpointDecision.graph_id == g.graph_id)
        .join(models.DataItem, models.DataItem.item_id == models.CheckpointDecision.confirmation_item_id)
        .where(~g.experiment)
        .distinct()
    ):
        decided_roles[(pid, encounter_id)].add(StaffRole(reviewer))
    # Critical Red-flag Alerts of graphs still running, so a patient moves up before slower model nodes
    # finish and the checkpoint opens (Red-flag never waits on a model). Once the checkpoint waits, its
    # own alerts count instead. Outputs are found through each node run's output ids, so a cache hit (an
    # Alerts row owned by an earlier graph) counts too. A rule counts once per visit: two graphs of the
    # same encounter read the same chief complaint or vitals and raise the same Alert.
    early_critical: dict[tuple[str, str | None], set[str]] = defaultdict(set)
    run, out = models.NodeRunRow, models.Output
    for pid, encounter_id, payload in await session.execute(
        select(g.patient_id, g.encounter_id, out.payload)
        .join(run, run.graph_id == g.graph_id)
        .join(out, run.output_ids.contains(func.jsonb_build_array(out.output_id)))
        .where(~g.experiment,
               or_(g.status.in_([GraphStatus.COMPILED.value, GraphStatus.RUNNING.value]),
                   g.encounter_id.in_(list(managed))),
               out.output_type == TypeName.ALERTS.value, out.origin == "node")
    ):
        early_critical[(pid, encounter_id)].update(
            a.get("rule_id", "") for a in payload.get("alerts", [])
            if a.get("severity") == AlertSeverity.CRITICAL.value
        )
    item = models.DataItem
    last_item = {
        (pid, encounter_id): at for pid, encounter_id, at in await session.execute(
            select(item.patient_id, item.encounter_id, func.max(item.created_at))
            .where(store.live_items()).group_by(item.patient_id, item.encounter_id)
        )
    }

    entries = []
    for p in patients:
        visit = (p.patient_id, p.encounter_id)
        pending = waiting.get(visit, [])
        if p.encounter_id in managed:
            work = managed_work[p.encounter_id]
            if not managed_visible or (not work and role != StaffRole.ADMIN):
                continue
            first = min(work, key=lambda task: (
                task.status != WorkStatus.OPEN, list(NEXT_STAGE).index(STAGE_OF_ROLE[StaffRole(task.owner_role)]),
            ), default=None)
            entries.append(QueueEntry(
                patient=patient_out(p),
                stage=STAGE_OF_ROLE[StaffRole(first.owner_role)] if first else Stage.DONE,
                waiting_for=StaffRole(first.owner_role) if first else None,
                latest_graph_id=first.graph_id if first else None,
                pending_checkpoints=sum(task.checkpoint_node_id is not None and task.compile_job_id is not None
                                        and task.status == WorkStatus.OPEN for task in work),
                critical_alerts=len(early_critical.get(visit, set())),
                updated_at=max((task.updated_at for task in work), default=last_item.get(visit, p.created_at)),
            ))
            continue
        if role != StaffRole.ADMIN and pending:
            pending = [cp for cp in pending if cp.reviewer_role == role]
            if not pending:
                continue  # waiting only on other reviewers
        current = graphs.get(visit, [])
        if pending:
            # The earliest stage waiting; within it the newest graph, which was compiled from the most data.
            rank = {r.graph_id: i for i, r in enumerate(current)}
            made = {r.graph_id: r.created_at for r in current}
            first = min(pending, key=lambda cp: (list(NEXT_STAGE).index(STAGE_OF_ROLE[cp.reviewer_role]),
                                                 -rank.get(cp.graph_id, -1)))
            stage, waiting_for = STAGE_OF_ROLE[first.reviewer_role], first.reviewer_role
            graph_id, graph_at = first.graph_id, made.get(first.graph_id)
        else:
            done = [STAGE_OF_ROLE[r] for r in decided_roles.get(visit, ()) if r in STAGE_OF_ROLE]
            last = max(done, key=list(NEXT_STAGE).index) if done else None
            stage, waiting_for = (NEXT_STAGE[last] if last else Stage.T1_NURSE), None
            if role != StaffRole.ADMIN and stage != STAGE_OF_ROLE[role]:
                continue
            wanted = next((r for r, st in STAGE_OF_ROLE.items() if st == stage), None)
            chosen = next((r for r in reversed(current) if r.reviewer_role == wanted), None)
            chosen = chosen or (current[-1] if current else None)
            graph_id, graph_at = (chosen.graph_id, chosen.created_at) if chosen else (None, None)
        times = [p.created_at, last_item.get(visit), graph_at]
        times += [cp.created_at for cp in pending]
        entries.append(
            QueueEntry(
                patient=patient_out(p),
                stage=stage,
                waiting_for=waiting_for,
                latest_graph_id=graph_id,
                pending_checkpoints=len(pending),
                critical_alerts=len(early_critical.get(visit, set()) | {
                    a.rule_id for cp in pending for a in cp.alerts if a.severity == AlertSeverity.CRITICAL
                }),
                updated_at=max(t for t in times if t is not None),
            )
        )
    # Critical alerts first, then whoever has waited longest.
    entries.sort(key=lambda e: (-e.critical_alerts, e.updated_at))
    return entries
