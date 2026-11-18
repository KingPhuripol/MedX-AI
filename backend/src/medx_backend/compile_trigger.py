"""The wake-up hint after a data item is saved. The compile itself is a durable job.

POST /patients/{id}/items saves a compile job (medx_backend.runtime.jobs) in the same transaction
as the item, then, after the commit, calls `app.state.compile_trigger` with `(patient_id, item_id)`.
With the runtime on, the trigger is `Runtime.trigger`, which only wakes the runner; otherwise it is
`no_compile`. The trigger can't lose work: if it fails or is never called, the runtime's periodic
scan still finds the job.

Rules for a trigger:
- It is called once per new item that starts a stage. A repost of the same item doesn't call it.
- A ConfirmedResult from a checkpoint decision doesn't call it: a confirmation does not trigger
  recompilation by itself (DESIGN.md C4).
- It should return quickly.
- If it raises, the error is logged and the request still succeeds, because the item and its job are saved.
"""

import logging
from typing import Protocol

log = logging.getLogger("medx_backend.compile_trigger")


class CompileTrigger(Protocol):
    async def __call__(self, patient_id: str, item_id: str) -> None: ...


async def no_compile(patient_id: str, item_id: str) -> None:
    """The trigger when this process runs no runtime: do nothing (a runtime elsewhere scans for the job)."""


async def fire(trigger: CompileTrigger, patient_id: str, item_id: str) -> None:
    """Call the trigger; log and swallow its errors."""
    try:
        await trigger(patient_id, item_id)
    except Exception:
        log.exception("compile trigger failed")  # no patient or item ids in logs; the request id is enough
