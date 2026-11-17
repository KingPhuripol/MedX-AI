import asyncio
from datetime import UTC, datetime

import pytest
from conftest import EXTERNAL, OWN, FakeServer
from medx_contracts.common import DataPolicy, Source, SourceKind
from medx_contracts.data import ClinicalText, TextKind
from medx_contracts.examples import demo_t1_outputs
from medx_contracts.graph import ProviderRef
from medx_contracts.nodes import ProviderKind

from medx_gateway.calllog import CallStatus
from medx_gateway.errors import GatewayError, PolicyError
from medx_gateway.policy import check_policy, request_policy

MSG = [{"role": "user", "content": "hello"}]


def mimic_note() -> ClinicalText:
    """A MIMIC-sourced item (no MIMIC content; only the source marks it local_only)."""
    return ClinicalText(item_id="it-mimic", patient_id="p-x", available_at=datetime(2026, 1, 1, tzinfo=UTC),
                        source=Source(kind=SourceKind.MIMIC_IV_NOTE), kind=TextKind.CLINICAL_NOTE, text="placeholder")


def synthetic() -> list:
    out = demo_t1_outputs()
    return [out["read_text"], out["read_vitals"]]


def test_mimic_item_is_local_only():
    assert mimic_note().data_policy is DataPolicy.LOCAL_ONLY


def test_request_policy_is_most_restrictive_and_fails_safe():
    assert request_policy(synthetic()) is DataPolicy.EXTERNAL_ALLOWED
    assert request_policy([*synthetic(), mimic_note()]) is DataPolicy.LOCAL_ONLY
    assert request_policy(synthetic(), DataPolicy.LOCAL_ONLY) is DataPolicy.LOCAL_ONLY
    assert request_policy([]) is DataPolicy.LOCAL_ONLY  # unknown origin
    assert request_policy([], DataPolicy.EXTERNAL_ALLOWED) is DataPolicy.EXTERNAL_ALLOWED


def test_own_model_may_receive_local_only():
    assert check_policy(ProviderKind.OWN_MODEL, [mimic_note()]) is DataPolicy.LOCAL_ONLY
    assert check_policy(ProviderKind.OWN_MODEL, []) is DataPolicy.LOCAL_ONLY


def test_external_refuses_local_only():
    with pytest.raises(PolicyError, match="it-mimic"):
        check_policy(ProviderKind.EXTERNAL_MODEL, [*synthetic(), mimic_note()])
    derived = demo_t1_outputs()["read_text"].model_copy(update={"data_policy": DataPolicy.LOCAL_ONLY})
    with pytest.raises(PolicyError, match="o-t1-text"):
        check_policy(ProviderKind.EXTERNAL_MODEL, [derived])
    with pytest.raises(PolicyError, match="fail safe"):
        check_policy(ProviderKind.EXTERNAL_MODEL, [])
    with pytest.raises(PolicyError, match="declared local_only"):
        check_policy(ProviderKind.EXTERNAL_MODEL, synthetic(), DataPolicy.LOCAL_ONLY)


def test_external_allows_synthetic():
    assert check_policy(ProviderKind.EXTERNAL_MODEL, synthetic()) is DataPolicy.EXTERNAL_ALLOWED
    assert check_policy(ProviderKind.EXTERNAL_MODEL, [], DataPolicy.EXTERNAL_ALLOWED) is DataPolicy.EXTERNAL_ALLOWED


def test_gateway_refuses_before_sending_and_logs_it(make_gateway):
    server = FakeServer(["hi"])
    gw = make_gateway(server)
    with pytest.raises(PolicyError) as err:
        asyncio.run(gw.chat(EXTERNAL, MSG, inputs=[mimic_note()]))
    assert server.requests == []
    [rec] = gw.call_log.read()
    assert err.value.call_ids == [rec.call_id]
    assert rec.status is CallStatus.REFUSED and rec.data_policy is None and rec.input_ids == ["it-mimic"]
    # the same request to the own model goes through
    r = asyncio.run(gw.chat(OWN, MSG, inputs=[mimic_note()]))
    assert r.text == "hi" and gw.call_log.get(r.call_id).data_policy is DataPolicy.LOCAL_ONLY


def test_guard_uses_registry_kind_not_callers_claim(make_gateway):
    gw = make_gateway(FakeServer(["hi"]))
    with pytest.raises(GatewayError, match="registry says external_model"):
        asyncio.run(gw.chat(ProviderRef(kind=ProviderKind.OWN_MODEL, name=EXTERNAL), MSG, inputs=[mimic_note()]))
