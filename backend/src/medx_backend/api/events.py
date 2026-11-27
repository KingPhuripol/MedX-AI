"""Live events for the dashboard as Server-Sent Events (S1-R63). The streaming is in medx_backend.live.

Auth is the staff bearer token in the `Authorization` header, as for every other endpoint. Tokens
in the query string are not accepted, because URLs end up in logs. Browser `EventSource` can't send
headers, so the dashboard uses a fetch-based SSE client (e.g. @microsoft/fetch-event-source).

Try it:

    TOKEN=$(curl -s localhost:8000/auth/login -H 'content-type: application/json' \\
        -d '{"username":"nurse-demo","password":"medx-demo"}' | jq -r .access_token)
    curl -N localhost:8000/events -H "Authorization: Bearer $TOKEN"
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from .. import live, models, store
from ..db import get_session
from ..deps import require
from ..errors import responses
from ..permissions import Action
from ..security import JWT_LEEWAY_SECONDS, read_claims

router = APIRouter(tags=["events"])


@router.get(
    "/events",
    response_class=Response,
    responses={
        200: {
            "description": "Server-sent events: `id`, `event: <Event.type>` and `data: <Event as JSON>`.",
            "content": {"text/event-stream": {"schema": {"$ref": "#/components/schemas/Event"}}},
        },
        **responses(401, 403, 404, 422),
    },
    summary="Server-sent events for live dashboard updates",
)
async def events(
    request: Request,
    patient_id: str | None = Query(default=None),
    workflow: bool = Query(default=False, description="Include workflow_updated notifications."),
    last_event_id: int | None = Header(default=None, alias="Last-Event-ID", ge=0),
    user: models.User = Depends(require(Action.READ_EVENTS)),
    session: AsyncSession = Depends(get_session),
):
    """Events committed after the stream opens, or after `Last-Event-ID` when it is sent.

    `patient_id` limits the stream to one patient. A heartbeat comment comes every 15 s. The
    stream ends when the login token expires or the account is deactivated.
    """
    if patient_id is not None:
        await store.get_patient(session, patient_id)
    await session.close()  # the stream must not hold a pooled connection for hours
    state = request.app.state
    token = request.headers["authorization"].split(" ", 1)[1]  # already checked by require()
    # The same leeway login checks allow, so a reconnect after the stream ends gets 401.
    until = datetime.fromtimestamp(read_claims(token, state.settings)["exp"] + JWT_LEEWAY_SECONDS, UTC)
    return StreamingResponse(
        live.stream(
            state.events, state.sessionmaker, patient_id=patient_id, workflow=workflow, last_event_id=last_event_id,
            user_id=user.user_id, until=until,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
