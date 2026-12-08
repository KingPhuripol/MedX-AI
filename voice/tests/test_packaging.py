"""Docker and compose: no .env file reaches the image, explicit copies only, the worker gets a listed set of
variables (not the whole .env), LiveKit ships no usable keys and binds to 127.0.0.1. Text checks only."""

from __future__ import annotations

import re
from pathlib import Path

from medx_voice.config import VoiceSettings

REPO = Path(__file__).resolve().parents[2]


def _service(name: str) -> str:
    text = (REPO / "docker-compose.yml").read_text("utf-8")
    m = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][\w-]*:\n|^volumes:)", text, re.MULTILINE | re.DOTALL)
    assert m, name
    return m.group(1)


def test_dockerignore_excludes_every_env_file_at_any_depth():
    lines = {line.strip() for line in (REPO / ".dockerignore").read_text("utf-8").splitlines()}
    assert {".env*", "**/.env*"} <= lines


def test_voice_image_copies_explicit_paths_only():
    copies = [line for line in (REPO / "voice" / "Dockerfile").read_text("utf-8").splitlines()
              if line.startswith("COPY ")]
    assert not any(re.match(r"COPY (voice|\.)/? ", c) for c in copies), copies
    assert not any(".env" in c for c in copies)


def test_compose_voice_gets_a_listed_environment_only():
    voice = _service("voice")
    assert "env_file" not in voice
    assert "MEDX_VOICE_SERVICE_TOKEN:" in voice and "PAXA_API_KEY:" in voice


def test_compose_livekit_ships_no_usable_keys_and_binds_locally():
    livekit = _service("livekit")
    assert ":-medx-dev-key" not in livekit and "dev-only-insecure" not in livekit
    assert "LIVEKIT_API_KEY:-}" in livekit and "exit 1" in livekit
    ports = re.findall(r'- "([^"]+)"', livekit)
    assert ports and all(p.startswith("127.0.0.1:") for p in ports)


def test_empty_secret_variables_count_as_unset(monkeypatch):
    for name in ("PAXA_API_KEY", "MEDX_VOICE_SERVICE_TOKEN", "MEDX_VOICE_CUDA_UUID", "MEDX_VOICE_VISAI_API_KEY"):
        monkeypatch.setenv(name, "")
    s = VoiceSettings()
    assert s.paxa_api_key is None and s.service_token is None and s.cuda_uuid is None and s.visai_api_key is None
