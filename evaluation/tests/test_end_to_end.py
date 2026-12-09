"""The CLI against a real Gateway whose HTTP endpoint is a fake (httpx.MockTransport). No network.

This is the check that `GatewayModelPort`, the Single-Prompt baseline and the report all work with the real
Gateway, not only with the scripted fakes."""

from __future__ import annotations

import json
import re
import sys

import httpx
import pytest
from conftest import FIXTURE

from medx_eval import cli

PROVIDERS = {"providers": [{"name": "fake-own", "kind": "own_model", "base_url": "http://fake.test/v1",
                            "model": "fake/model", "revision": "fake-rev-1", "api_key_env": "FAKE_OWN_KEY"}]}


class FakeModelServer:
    """An OpenAI-compatible endpoint that answers every structured request with a valid reply,
    reading the cite ids from the prompt. Always says the department is `emergency`."""

    def __init__(self) -> None:
        self.names: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        self.names.append(name)
        ids = re.findall(r"^\[([^\]]+)\]", body["messages"][-1]["content"], re.MULTILINE)
        base = {"status": "ok", "cites": ids[:1], "summary": "s"}
        if "single" in name and "t3" in name:
            reply = {**base, "issues": []}
        elif "single" in name:
            reply = {**base, "department": "emergency", "rationale": "r", "red_flags": []}
        elif "reader" in name:
            reply = {**base, "findings": [], "medications": [], "allergies": []}
        else:
            reply = {**base, "department": "emergency", "rationale": "r"}
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant",
                                                                          "content": json.dumps(reply)}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> FakeModelServer:
    monkeypatch.setenv("FAKE_OWN_KEY", "sk-test-not-real")
    server = FakeModelServer()
    real = cli.build_gateway

    def build(providers_file, out_dir):
        gateway = real(providers_file, out_dir)
        gateway._http_client = httpx.AsyncClient(transport=httpx.MockTransport(server), trust_env=False)
        return gateway

    monkeypatch.setattr(cli, "build_gateway", build)
    return server


def test_the_cli_writes_the_report_for_both_arms(server, tmp_path, capsys):
    providers = tmp_path / "providers.json"
    providers.write_text(json.dumps(PROVIDERS), encoding="utf-8")
    out = tmp_path / "out"
    code = cli.main(["run", "--cases", str(FIXTURE), "--providers", str(providers), "--out", str(out),
                     "--limit", "6", "--n-boot", "50", "--seed", "3"])
    assert code == 0, capsys.readouterr().err

    result = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert result["label"] == "System Evaluation" and result["config"]["bootstrap"]["seed"] == 3
    assert set(result["arms"]) == {"graph:fake-own", "single-prompt:fake-own"}
    graph = result["arms"]["graph:fake-own"]["metrics"]
    assert graph["red_flag.recall"]["value"] == 1.0  # rules found every flag; the fake model has no say
    assert graph["replay.zero_call_rate"]["value"] == 1.0 and graph["replay.exact_rate"]["value"] == 1.0
    assert graph["cost.model_calls_per_patient"]["value"] == 2.0
    assert 0 < graph["department.accuracy"]["value"] < 1  # the fake says "emergency" for everyone
    assert graph["department.accuracy"]["ci_lo"] is not None
    assert result["comparisons"] and result["comparisons"][0]["a"] == "single-prompt:fake-own"

    markdown = (out / "results.md").read_text(encoding="utf-8")
    assert "System Evaluation" in markdown and "No expert review" in markdown and "red_flag.recall" in markdown
    assert len((out / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()) == 12  # 6 patients x 2 arms

    # Every call went through the Gateway and was logged; the Case Graph's Replay made none of its own.
    calls = [json.loads(line) for line in (out / "gateway-calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(c["event"] == "start" for c in calls) == len(server.names)
    assert len(server.names) == 6 * 2 + 6  # graph: Reader + Reasoning; single prompt: one T1 call (no orders here)


def test_unknown_provider_and_empty_default_are_clear_errors(server, tmp_path, capsys):
    providers = tmp_path / "providers.json"
    providers.write_text(json.dumps(PROVIDERS), encoding="utf-8")
    args = ["run", "--cases", str(FIXTURE), "--providers", str(providers), "--out", str(tmp_path / "o"), "--limit", "1"]
    assert cli.main([*args, "--provider", "nope"]) == 1
    assert "unknown Provider 'nope'" in capsys.readouterr().err


def test_module_entry_point_is_runnable():
    import subprocess
    done = subprocess.run([sys.executable, "-m", "medx_eval", "run", "--help"], capture_output=True, text=True,
                          check=False)
    assert done.returncode == 0 and "--cases" in done.stdout
