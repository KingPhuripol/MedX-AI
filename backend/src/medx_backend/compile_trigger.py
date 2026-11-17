"""Where the Case Graph Compiler (S1-R65) will plug in. The Compiler itself is not built here.

When a new data item is saved, POST /patients/{id}/items calls `app.state.compile_trigger` with
`(patient_id, item_id)`, after the item and its `item_added` event are committed. Until the
Compiler exists, the trigger is `no_compile`, which does nothing, and the response keeps
`graph_id: null`.

To plug the Compiler in, set `app.state.compile_trigger` to anything that matches
`CompileTrigger`. Rules for it:
- It is called once per new item. A repost of the same item doesn't call it.
- A ConfirmedResult from a checkpoint decision doesn't call it: a confirmation does not trigger
  recompilation by itself (DESIGN.md C4).
- It should return quickly. Start the compile and run as asyncio tasks (docs/decisions/stack.md
  section 2) and report progress with medx_backend.events (graph_compiled, node_updated,
  checkpoint_waiting).
- If it raises, the error is logged and the request still succeeds, because the item is saved.
"""

import logging
from typing import Protocol

log = logging.getLogger("medx_backend.compile_trigger")


class CompileTrigger(Protocol):
    async def __call__(self, patient_id: str, item_id: str) -> None: ...


async def no_compile(patient_id: str, item_id: str) -> None:
    """The default until the Compiler exists: do nothing."""


async def fire(trigger: CompileTrigger, patient_id: str, item_id: str) -> None:
    """Call the trigger; log and swallow its errors."""
    try:
        await trigger(patient_id, item_id)
    except Exception:
        log.exception("compile trigger failed")  # no patient or item ids in logs; the request id is enough
