"""CallSink protocol: start is persisted before egress, finish records the outcome, sink failures are safe."""

import asyncio
import json

import httpx
import pytest
from conftest import OWN, FakeServer, client, registry
from medx_contracts.common import DataPolicy

from medx_gateway.calllog import CallSink, CallStatus, JsonlCallSink, MemoryCallSink
from medx_gateway.errors import CallLogError
from medx_gateway.gateway import Gateway
from medx_gateway.tasks import run_t1_department

MSG = [{"role": "user", "content": "Say hello!"}]
OPEN = DataPolicy.EXTERNAL_ALLOWED
GOOD = {"status": "ok", "summary": "Dyspnea and fever; SpO2 91%.", "department": "emergency",
        "rationale": "Hypoxia with a Red-flag alert.", "cites": ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]}


def gateway(server: FakeServer, sink) -> Gateway:
    return Gateway(registry(), sink, http_client=client(server))


class OrderedSink(MemoryCallSink):
    """Records the order of sink events relative to outbound requests."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    async def start(self, attempt):
        await super().start(attempt)
        self.events.append("start")

    async def finish(self, call_id, outcome):
        await super().finish(call_id, outcome)
        self.events.append(f"finish:{outcome.status.value}")


class FailingSink(MemoryCallSink):
    def __init__(self, *, fail_start: bool = False, fail_finish: bool = False) -> None:
        super().__init__()
        self.fail_start, self.fail_finish = fail_start, fail_finish

    async def start(self, attempt):
        if self.fail_start:
            raise ConnectionError("db down: postgres://user:secret@db")
        await super().start(attempt)

    async def finish(self, call_id, outcome):
        if self.fail_finish:
            raise ConnectionError("db down")
        await super().finish(call_id, outcome)


def test_sinks_satisfy_the_protocol(tmp_path):
    assert isinstance(MemoryCallSink(), CallSink) and isinstance(JsonlCallSink(tmp_path / "x.jsonl"), CallSink)


def test_start_is_persisted_before_the_request(tmp_path):
    events: list[str] = []

    def reply(request):
        events.append("request")
        return httpx.Response(200, json={"choices": [{"index": 0, "finish_reason": "stop",
                                                       "message": {"role": "assistant", "content": "hi"}}]})

    gw = gateway(FakeServer([reply]), OrderedSink(events))
    asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert events == ["start", "request", "finish:ok"]


def test_failed_start_blocks_the_request():
    server = FakeServer(["hi"])
    gw = gateway(server, FailingSink(fail_start=True))
    with pytest.raises(CallLogError, match="nothing was sent") as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    assert server.requests == [] and "secret" not in str(err.value)


def test_failed_finish_is_raised_with_the_call_id():
    server = FakeServer(["hi"])
    sink = FailingSink(fail_finish=True)
    gw = gateway(server, sink)
    with pytest.raises(CallLogError) as err:
        asyncio.run(gw.chat(OWN, MSG, data_policy=OPEN))
    [rec] = sink.read()
    assert len(server.requests) == 1 and err.value.call_ids == [rec.call_id]
    assert rec.status is None  # started, outcome unknown


def test_memory_sink_records_a_full_node_run():
    sink = MemoryCallSink()
    gw = gateway(FakeServer(["not json", json.dumps(GOOD)]), sink)
    r = asyncio.run(run_t1_department(gw, OWN))
    first, second = sink.read()
    assert [first.call_id, second.call_id] == r.call_ids
    assert (first.status, first.error_code, first.attempt) == (CallStatus.INVALID_OUTPUT, "validation", 1)
    assert (second.status, second.attempt) == (CallStatus.OK, 2)
    assert second.usage.total_tokens == 15 and second.data_policy is OPEN and second.cost_usd is None


def test_memory_sink_rejects_unknown_or_repeated_finishes():
    from medx_gateway.calllog import CallAttempt, CallOutcome, new_call_id, now

    sink = MemoryCallSink()
    outcome = CallOutcome(status=CallStatus.OK, finished_at=now())
    with pytest.raises(ValueError, match="never started"):
        asyncio.run(sink.finish("gc-x", outcome))
    a = CallAttempt(call_id=new_call_id(), started_at=now(), provider_name="p", provider_kind="rules", adapter="rules")
    asyncio.run(sink.start(a))
    asyncio.run(sink.finish(a.call_id, outcome))
    with pytest.raises(ValueError, match="already finished"):
        asyncio.run(sink.finish(a.call_id, outcome))


def test_cancelled_attempt_is_finished_in_the_sink():
    async def hang(request):
        await asyncio.sleep(3600)

    sink = MemoryCallSink()
    gw = gateway(FakeServer([hang]), sink)
    ids: list[str] = []

    async def run():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gw.chat(OWN, MSG, data_policy=OPEN, call_id_sink=ids), 0.2)

    asyncio.run(run())
    [rec] = sink.read()
    assert ids == [rec.call_id] and rec.status is CallStatus.CANCELLED and rec.error_code == "cancelled"
