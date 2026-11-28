"""T1 node handlers (S1-R74): Red-flag rules, Reader: Vitals & Labs rules, the registry."""

from __future__ import annotations

import asyncio
from datetime import datetime

from conftest import lab, vitals
from medx_contracts import examples as ex
from medx_contracts.common import TypeName
from medx_contracts.graph import GraphNode, ProviderRef
from medx_contracts.model_io import RunContext
from medx_contracts.nodes import NodeKind, ProviderKind
from medx_contracts.outputs import AlertSeverity, check_output

from medx_graph import FailureKind, NodeFailure, demo_profile, t1_registry
from medx_graph.nodes import red_flag
from medx_graph.nodes import vitals as vitals_reader

AT = datetime(2026, 11, 12, 9, 10, tzinfo=ex.BKK)


def node(kind: NodeKind, provider: ProviderRef | None = None) -> GraphNode:
    return GraphNode(node_id="n", kind=kind, provider=provider or demo_profile().provider(kind), input_item_ids=["x"])


def ctx(kind: NodeKind) -> RunContext:
    return RunContext(graph_id="g", node_id="n", kind=kind, produced_at=AT, id_prefix="o-g-n")


def run(handler, kind, inputs, provider=None):
    return asyncio.run(handler(node(kind, provider), ctx(kind), inputs))


def demo_vitals():
    return next(i for i in ex.demo_items() if i.item_id == "it-vitals")


def test_red_flag_on_the_demo_vitals():
    res = run(red_flag.run_red_flag, NodeKind.RED_FLAG, [demo_vitals()])
    (alerts,) = res.outputs
    assert alerts.rule_set_version == red_flag.RULE_SET_VERSION
    assert [(a.rule_id, a.severity) for a in alerts.alerts] == [
        ("vitals.spo2_lt_92", AlertSeverity.WARNING), ("vitals.rr_ge_24", AlertSeverity.WARNING),
        ("news2.score_ge_7", AlertSeverity.CRITICAL), ("coverage.news2_incomplete", AlertSeverity.INFO),
        ("coverage.no_intake_text", AlertSeverity.INFO)]
    assert alerts.alerts[0].evidence == ["it-vitals"] and alerts.cites == ["it-vitals"]
    assert check_output(alerts, [demo_vitals()]) == []


def test_red_flag_fires_only_the_most_severe_rule_per_direction():
    alerts = red_flag.check_vitals(vitals(spo2=85, heart_rate=35, sbp=200))
    assert {a.rule_id for a in alerts} == {"vitals.spo2_lt_90", "vitals.hr_lt_40", "vitals.sbp_ge_180"}
    assert red_flag.check_vitals(vitals(heart_rate=80, spo2=98)) == []


def test_red_flag_without_vitals_says_so():
    (alerts,) = run(red_flag.run_red_flag, NodeKind.RED_FLAG, []).outputs
    assert [a.rule_id for a in alerts.alerts] == ["coverage.no_vitals", "coverage.no_intake_text"]
    assert alerts.alerts[0].severity is AlertSeverity.INFO


def test_handlers_refuse_a_provider_they_do_not_implement():
    other = ProviderRef(kind=ProviderKind.RULES, name="rules:redflag", model_version="9.9")
    res = run(red_flag.run_red_flag, NodeKind.RED_FLAG, [demo_vitals()], provider=other)
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED
    other = ProviderRef(kind=ProviderKind.RULES, name="rules:other", model_version=vitals_reader.RULES_VERSION)
    res = run(vitals_reader.run_vitals_labs, NodeKind.READER_VITALS_LABS, [demo_vitals()], provider=other)
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED


def test_vitals_reader_reports_what_it_read():
    inputs = [demo_vitals()]
    (out,) = run(vitals_reader.run_vitals_labs, NodeKind.READER_VITALS_LABS, inputs).outputs
    assert out.read_types == [TypeName.VITALS]
    assert {f.label for f in out.findings} == {"high heart rate", "high respiratory rate", "high temperature", "low SpO2"}
    assert "HR 108/min" in out.summary
    assert check_output(out, inputs) == []


def test_labs_reader_uses_flags_and_reference_ranges():
    inputs = [lab(value=2.0), next(i for i in ex.demo_items() if i.item_id == "it-cbc")]
    (out,) = run(vitals_reader.run_vitals_labs, NodeKind.READER_VITALS_LABS, inputs).outputs
    assert out.read_types == [TypeName.LAB_SERIES]
    assert {f.label for f in out.findings} == {"high Creatinine", "high WBC"}
    assert check_output(out, inputs) == []


def test_vitals_reader_without_items_is_invalid_input():
    res = run(vitals_reader.run_vitals_labs, NodeKind.READER_VITALS_LABS, [])
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.INVALID_INPUT


def test_registry_reports_unsupported_nodes():
    registry = t1_registry(model=None)
    image = node(NodeKind.READER_CXR)
    res = asyncio.run(registry.run(image, ctx(NodeKind.READER_CXR), []))
    assert isinstance(res, NodeFailure) and res.kind is FailureKind.UNSUPPORTED
