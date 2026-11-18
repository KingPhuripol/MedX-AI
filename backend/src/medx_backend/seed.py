"""Seed the dev database with demo users and the synthetic demo patient (S1-R59).

    uv run python -m medx_backend.seed

Safe to run again: anything already there is left as it is. Refuses to run unless
MEDX_ENVIRONMENT is "dev", because the demo users share one known password.

What it creates:
- users nurse-demo, doctor-demo, pharmacist-demo, admin-demo (password: MEDX_DEMO_PASSWORD);
- patient p-demo-001 with every item from medx_contracts.examples.demo_items(). The example CXR
  points to a placeholder file, so the seed uploads a small generated image and uses its FileRef.
  It is a synthetic role-play patient, so the seed sets its internal `external_speech_ok` flag
  (also on an existing p-demo-001 that lacks it): its voice sessions may use external speech
  services when MEDX_VOICE_EXTERNAL_SPEECH is on;
- the T1 graph g-demo-t1 with its Snapshot and node outputs, waiting at the nurse checkpoint.
"""

import asyncio
import hashlib
import struct
import sys
import zlib

from botocore.client import BaseClient
from medx_contracts import FileRef, NodeStatus, TypeName, check_graph
from medx_contracts.api import Sex
from medx_contracts.common import stable_hash
from medx_contracts.examples import ENCOUNTER, PATIENT, demo_items, demo_t1_graph, demo_t1_outputs
from medx_contracts.graph import GraphStatus
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import db, models, storage, store
from .config import Settings, get_settings
from .security import hash_password

DEMO_USERS = [
    ("nurse-demo", "Demo Nurse", "nurse"),
    ("doctor-demo", "Demo Doctor", "doctor"),
    ("pharmacist-demo", "Demo Pharmacist", "pharmacist"),
    ("admin-demo", "Demo Admin", "admin"),
]


def demo_png(size: int = 64) -> bytes:
    """A grey gradient PNG standing in for the demo chest X-ray. Generated, so clearly not patient data."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + bytes((x + y) * 255 // (2 * size - 2) for x in range(size)) for y in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)  # 8-bit greyscale
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


async def _demo_file(session: AsyncSession, s3: BaseClient, settings: Settings, now) -> FileRef:
    """Upload the demo image (same bytes every run, so the same key) and record it like an upload."""
    data = demo_png()
    sha = hashlib.sha256(data).hexdigest()
    key = f"patients/{PATIENT}/{sha}"
    ref = FileRef(uri=f"s3://{settings.s3_bucket}/{key}", content_type="image/png", sha256=sha, size_bytes=len(data))
    if await session.get(models.StoredFile, ref.uri) is None:
        await storage.ensure_bucket(s3, settings.s3_bucket)
        await asyncio.to_thread(s3.put_object, Bucket=settings.s3_bucket, Key=key, Body=data, ContentType="image/png")
        session.add(
            models.StoredFile(
                uri=ref.uri, patient_id=PATIENT, sha256=sha, content_type="image/png", size_bytes=len(data),
                uploaded_by="admin-demo", created_at=now,
            )
        )
    return ref


async def seed(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, s3: BaseClient) -> list[str]:
    """Insert what is missing. Returns a line per thing created."""
    if settings.environment != "dev":
        raise RuntimeError("the demo seed only runs when MEDX_ENVIRONMENT=dev")
    created: list[str] = []
    now = store.now()
    async with sessionmaker() as session:
        password_hash = hash_password(settings.demo_password)
        for user_id, name, role in DEMO_USERS:
            if await session.get(models.User, user_id) is None:
                session.add(
                    models.User(
                        user_id=user_id, username=user_id, display_name=name, role=role,
                        password_hash=password_hash, active=True, created_at=now,
                    )
                )
                created.append(f"user {user_id}")
        await session.flush()

        patient = await session.get(models.Patient, PATIENT)
        if patient is None:
            session.add(
                models.Patient(
                    patient_id=PATIENT, display_name="Demo Patient (synthetic)", sex=str(Sex.UNKNOWN), age_years=58,
                    encounter_id=ENCOUNTER, synthetic=True, external_speech_ok=True, created_at=now,
                    created_by="admin-demo",
                )
            )
            created.append(f"patient {PATIENT}")
            await session.flush()
        elif not patient.external_speech_ok:  # seeded before the flag existed
            patient.external_speech_ok = True
            store.audit(session, actor_id=None, action="patient_external_speech_allowed", patient_id=PATIENT,
                        target_id=PATIENT, via="seed")
            created.append(f"external_speech_ok on patient {PATIENT}")

        for item in demo_items():
            if await session.get(models.DataItem, item.item_id) is None:
                if item.data_type == TypeName.CXR_IMAGE:
                    item = item.model_copy(update={"file": await _demo_file(session, s3, settings, now)})
                await store.add_item_row(session, item, request_hash=stable_hash(item), author_id="admin-demo",
                                         created_at=now)
                created.append(f"item {item.item_id}")
        await session.flush()

        graph, snapshot = demo_t1_graph()
        if await session.get(models.Graph, graph.graph_id) is None:
            problems = check_graph(graph, snapshot)
            if problems:
                raise RuntimeError(f"demo T1 graph is invalid: {problems}")
            session.add(store.graph_row(graph, snapshot, status=GraphStatus.WAITING_CONFIRMATION))
            await session.flush()
            outputs = demo_t1_outputs()
            by_node: dict[str, list] = {}
            for out in outputs.values():
                session.add(store.output_row(out, origin="node", created_at=now))
                by_node.setdefault(out.node_id, []).append(out)
            for node in graph.nodes:
                outs = by_node.get(node.node_id, [])
                finished = outs[0].produced_at if outs else None
                session.add(
                    models.NodeRunRow(
                        graph_id=graph.graph_id, node_id=node.node_id,
                        status=NodeStatus.DONE if outs else NodeStatus.WAITING_CONFIRMATION,
                        output_ids=[o.output_id for o in outs], gateway_call_ids=[],
                        started_at=graph.created_at, finished_at=finished,
                    )
                )
            created.append(f"graph {graph.graph_id} (waiting at the nurse checkpoint)")
        await session.commit()
    return created


async def _main() -> int:
    settings = get_settings()
    engine = db.make_engine(settings)
    try:
        created = await seed(db.make_sessionmaker(engine), settings, storage.make_client(settings))
    except RuntimeError as e:
        print(f"seed: {e}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print("seed: " + (", ".join(created) if created else "nothing to add"))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
