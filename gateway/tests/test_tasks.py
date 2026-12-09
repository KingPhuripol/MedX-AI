"""T1 department suggestion end to end with a fake model: fixed I/O schemas from model_io.py."""

import asyncio
import json

import pytest
from conftest import OWN, OWN_REV, FakeServer
from medx_contracts.common import TypeName
from medx_contracts.model_io import DepartmentResponse, parse_response
from medx_contracts.nodes import NodeKind, ReasoningTask
from medx_contracts.workflow import ReferralDepartment

from medx_gateway.calllog import CallStatus
from medx_gateway.errors import InvalidOutputError
from medx_gateway.tasks import (
    PROMPT_VERSION,
    build_messages,
    decoding_schema,
    node_validator,
    run_node,
    run_t1_department,
    t1_department_context,
    t1_department_inputs,
)

IDS = ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]
GOOD = {"status": "ok", "summary": "Adult with 2-day dyspnea and fever; SpO2 91%.", "key_points": ["SpO2 91%"],
        "department": "emergency", "rationale": "Hypoxia with a Red-flag alert.", "alternatives": ["internal_medicine"],
        "cites": ["o-t1-text", "o-t1-vitals", "o-t1-alerts"]}


def test_prompt_shows_inputs_with_ids_and_schema():
    system, user = build_messages(NodeKind.REASONING, ReasoningTask.DEPARTMENT, t1_department_inputs())
    assert system["role"] == "system" and '"DepartmentResponse"' in system["content"]
    for i in IDS:
        assert f"[{i}]" in user["content"]


def test_decoding_schema_is_a_stricter_contract_schema():
    s = decoding_schema(NodeKind.REASONING, ReasoningTask.DEPARTMENT, IDS, allow_abstain=True)
    dept, abstain = s["$defs"]["DepartmentResponse"], s["$defs"]["AbstainResponse"]
    assert dept["required"][0] == "status" and "cites" in dept["required"]
    assert abstain["required"][0] == "status" and "cites" not in abstain["properties"]
    assert dept["properties"]["cites"]["items"]["enum"] == sorted(IDS)
    assert dept["properties"]["cites"]["minItems"] == 1
    assert next(iter(dept["properties"])) == "status" and list(dept["properties"])[-1] == "cites"
    # Readers: cites limited to the shown ids, but may be empty (Findings don't require cites)
    r = decoding_schema(NodeKind.READER_TEXT, None, ["it-intake"])
    assert r["properties"]["cites"]["items"]["enum"] == ["it-intake"] and "minItems" not in r["properties"]["cites"]


def test_t1_department_end_to_end(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    r = asyncio.run(run_t1_department(gw, OWN))
    assert isinstance(r.response, DepartmentResponse) and r.problems == []
    assert [o.output_type for o in r.outputs] == [TypeName.CASE_SUMMARY, TypeName.DEPARTMENT_SUGGESTION]
    assert r.outputs[1].department == "emergency" and r.outputs[1].output_id == f"o-t1-{OWN}-department"
    [rec] = gw.call_log.read()
    assert r.call_ids == [rec.call_id] and rec.input_ids == IDS and rec.params["prompt_version"]
    body = server.bodies()[0]
    assert body["response_format"]["json_schema"]["name"] == "reasoning_department_response"
    assert body["response_format"]["json_schema"]["schema"] == decoding_schema(
        NodeKind.REASONING, ReasoningTask.DEPARTMENT, IDS)
    assert rec.prompt_revision == PROMPT_VERSION and rec.graph_id == "g-demo-t1" and rec.node_id == "reasoning"
    assert r.revision == OWN_REV and r.provider_name == OWN and r.prompt_revision == PROMPT_VERSION


ABSTAIN = {"status": "abstain", "reason": "No complaint stated.", "missing_data": ["chief complaint"]}


def test_decoding_schema_offers_abstain_unless_strict():
    """R24 B3 / model_io behaviour 3: soft abstention is allowed; allow_abstain=False is the strict option."""
    s = decoding_schema(NodeKind.REASONING, ReasoningTask.DEPARTMENT, IDS)
    assert "AbstainResponse" in json.dumps(s)
    strict = decoding_schema(NodeKind.REASONING, ReasoningTask.DEPARTMENT, IDS, allow_abstain=False)
    assert "anyOf" not in strict and "AbstainResponse" not in json.dumps(strict)
    assert strict["title"] == "DepartmentResponse" and strict["required"][0] == "status"
    system = build_messages(NodeKind.REASONING, ReasoningTask.DEPARTMENT, t1_department_inputs())[0]["content"]
    assert '"abstain"' in system
    strict_system = build_messages(NodeKind.REASONING, ReasoningTask.DEPARTMENT, t1_department_inputs(),
                                   allow_abstain=False)[0]["content"]
    assert "AbstainResponse" not in strict_system and "do not abstain" in strict_system


def test_model_abstention_is_stored(make_gateway):
    """Soft abstention: the data arrived but doesn't support an answer. One call, stored as Abstention."""
    gw = make_gateway(FakeServer([json.dumps(ABSTAIN)]))
    r = asyncio.run(run_t1_department(gw, OWN))
    assert r.abstained and not r.abstained_by_rule and len(r.call_ids) == 1
    assert [o.output_type for o in r.outputs] == [TypeName.ABSTENTION]
    assert [x.status for x in gw.call_log.read()] == [CallStatus.OK]


def test_strict_validator_rejects_model_abstention():
    validate = node_validator(t1_department_context(OWN), t1_department_inputs(), allow_abstain=False)
    response, problem = validate(json.dumps(ABSTAIN))
    assert response is None and problem.code == "abstain_not_allowed"
    response, problem = node_validator(t1_department_context(OWN), t1_department_inputs())(json.dumps(ABSTAIN))
    assert problem is None and response.status == "abstain"


@pytest.mark.parametrize("bad", [
    {**GOOD, "cites": []},                    # CaseSummary must cite
    {**GOOD, "cites": ["it-invented"]},       # B2: unknown id
    {k: v for k, v in GOOD.items() if k != "status"},  # union tag missing
    {**GOOD, "confidence": 0.9},              # extra field (B5: no confidence scores)
])
def test_invalid_reply_is_retried_once(make_gateway, bad):
    gw = make_gateway(FakeServer([json.dumps(bad), json.dumps(GOOD)]))
    r = asyncio.run(run_t1_department(gw, OWN))
    assert r.problems == [] and len(r.call_ids) == 2
    assert [x.status for x in gw.call_log.read()] == [CallStatus.INVALID_OUTPUT, CallStatus.OK]


def test_still_invalid_after_retry_fails_the_node(make_gateway):
    gw = make_gateway(FakeServer(['{"status": "ok"}']))
    with pytest.raises(InvalidOutputError) as err:
        asyncio.run(run_t1_department(gw, OWN))
    assert len(err.value.call_ids) == 2


def test_rule_abstention_skips_the_model(make_gateway):
    server = FakeServer([json.dumps(GOOD)])
    gw = make_gateway(server)
    inputs = [x for x in t1_department_inputs() if x.output_id != "o-t1-vitals"]  # no Vitals reached the node
    r = asyncio.run(run_node(gw, OWN, t1_department_context("o-x"), inputs))
    assert r.abstained_by_rule and server.requests == [] and r.call_ids == []
    assert r.outputs[0].missing_data == ["vital signs (Vitals)"]


def test_contract_parse_still_accepts_what_decoding_allows():
    resp, err = parse_response(json.dumps(GOOD), NodeKind.REASONING, ReasoningTask.DEPARTMENT)
    assert err is None and resp.department == "emergency"


def test_department_codes_are_limited_to_referral_departments():
    """QA on staging: MedGemma returned urgent_care, orthopedics, ... Guided decoding now allows only the enum."""
    codes = [d.value for d in ReferralDepartment]
    for allow_abstain in (True, False):
        s = decoding_schema(NodeKind.REASONING, ReasoningTask.DEPARTMENT, IDS, allow_abstain=allow_abstain)
        dept = s["$defs"]["DepartmentResponse"] if allow_abstain else s
        assert dept["properties"]["department"]["enum"] == codes
        assert dept["properties"]["alternatives"]["items"] == {"type": "string", "enum": codes}
    # Other tasks are untouched.
    care = decoding_schema(NodeKind.REASONING, ReasoningTask.CARE, IDS)
    assert "cardiology" not in json.dumps(care)


def test_department_role_lists_the_allowed_codes():
    system = build_messages(NodeKind.REASONING, ReasoningTask.DEPARTMENT, t1_department_inputs())[0]["content"]
    role = system.split("\n\n")[0]
    assert ", ".join(d.value for d in ReferralDepartment) in role
    assert "e.g." not in role
