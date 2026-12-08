"""Worker settings, read from environment variables.

- `MEDX_VOICE_*`: the worker itself (agent name, backend, STT/TTS choice, intake limits).
- `MEDX_LIVEKIT_*`: the LiveKit server the worker registers with. The same names as the backend's, so one
  `.env` serves both; in docker compose the worker shares the livekit container's network (`ws://127.0.0.1:7880`).
- `PAXA_API_KEY`: the Paxa key, if any. Read from the environment only, kept as a `SecretStr`, never logged.

Values come from the process environment, then the repo-root `.env` (git-ignored), then `./.env`, the same
way as the Gateway. Tests build settings with `_env_file=None`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# src/medx_voice/config.py -> medx/ (the repo root, where the shared .env lives)
REPO_ROOT = Path(__file__).resolve().parents[3]
VOICE_ROOT = Path(__file__).resolve().parents[2]

SttProvider = Literal["text", "visai", "pathumma", "typhoon", "openthai", "paxa"]
NEMO_STT = frozenset({"pathumma", "typhoon"})
"""STT choices that run a NeMo model in this process (the asr extra)."""
TtsProvider = Literal["auto", "paxa", "prompts", "text"]


class VoiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEDX_VOICE_",
        env_file=(REPO_ROOT / ".env", ".env"),
        extra="ignore",
        populate_by_name=True,
    )

    # ---------------------------------------------------------------- dispatch
    agent_name: str = Field(default="medx-intake", min_length=1)
    """Explicit dispatch name. The worker only gets jobs dispatched to this name."""
    room_prefix: str = "medx-voice-"
    """Room name = prefix + session id. Must match backend `api/voice.py:room_name()`."""
    num_idle_processes: int = Field(default=1, ge=0, le=8)
    """Job processes LiveKit Agents keeps warm. Each one runs `prewarm`, which loads Typhoon, so keep it small."""
    max_jobs: int = Field(default=2, ge=1, le=32)
    """Sessions this worker runs at once. At this many it tells LiveKit it is full (load = jobs / max_jobs)."""

    # ---------------------------------------------------------------- backend
    backend_url: str = "http://localhost:8000"
    service_token: SecretStr | None = None
    """The `mxs_...` token of a `voice_agent` service account (read, claim, status and finalize its sessions)."""
    http_timeout_s: float = Field(default=10.0, gt=0)
    http_max_attempts: int = Field(default=4, ge=1, le=10)
    http_backoff_s: float = Field(default=0.5, ge=0)

    # ---------------------------------------------------------------- intake limits
    max_turns: int = Field(default=12, ge=1, le=50)
    """Questions the agent may ask, re-asks included."""
    time_budget_s: float = Field(default=480.0, gt=0)
    """Longest conversation, from the patient joining. Also capped by the session's expires_at."""
    turn_timeout_s: float = Field(default=25.0, gt=0)
    """Longest wait for one answer before the question counts as unanswered."""
    expiry_margin_s: float = Field(default=20.0, ge=0)
    """The conversation stops this long before expires_at, so `extracting` is reported while still allowed."""
    rejoin_grace_s: float = Field(default=15.0, ge=0)
    """How long to wait for a patient who left mid-conversation before ending it."""
    join_timeout_s: float = Field(default=120.0, gt=0)
    """How long to wait for the patient to join the room at all."""

    # ---------------------------------------------------------------- Gateway (extraction, optional question help)
    extraction_save_reserve_s: float = Field(default=20.0, ge=0)
    """Extraction stops this long before the backend's `extracting_deadline`, leaving time to save the intake."""
    extraction_fallback_s: float = Field(default=90.0, gt=0)
    """Extraction budget when the backend's deadline can't be read (it is read from the session record)."""
    extraction_provider: str = "qwen3.5-9b"
    """Gateway Provider name for extraction. Must be an own_model Provider for local_only sessions."""
    meaning_check_provider: str | None = None
    """Provider for the meaning check (meaning.py); None: the extraction Provider. A different model makes one
    model's misreading less likely to get through. Same data-policy rules as extraction."""
    asr_correction: bool = True
    """Let the model correct misheard medicine and test names before extraction (correction.py). ASR only."""
    asr_correction_share: float = Field(default=0.3, gt=0, lt=1)
    """Most of the extraction budget the correction may use; extraction gets the rest."""
    asr_correction_max_s: float = Field(default=15.0, gt=0)
    """And never longer than this."""
    question_help: bool = False
    """Let the model pick the next question among the remaining ones (rules still decide what is asked)."""

    # ---------------------------------------------------------------- STT
    stt: SttProvider = "visai"
    """visai (default, the ASR pick, R32): a client of a VISAI OpenSpeech inference server we run; needs
    MEDX_VOICE_VISAI_API_KEY and no extra in the worker. text: no ASR, the patient's answers arrive as typed data
    messages. pathumma and typhoon run a NeMo model in this process and need the asr extra."""
    visai_url: str = "http://127.0.0.1:18082"
    """Base URL of the VISAI OpenSpeech inference server (POST /v1/transcribe), run on a machine we control."""
    visai_api_key: SecretStr | None = None
    """MEDX_VOICE_VISAI_API_KEY: the server's SPEECH_API_KEY, sent as a Bearer token."""
    visai_mode: Literal["decoder", "ctc"] = "decoder"
    """decoder (attention decoder) or ctc (Flash, fastest, weaker on English drug names)."""
    visai_decode: Literal["beam", "greedy"] = "beam"
    """decoder only: beam is the card's Performance setup, greedy its Normal setup."""
    visai_lang: str = "auto"
    """auto, or a language code. auto: lang=th made the decoder write English speech in Thai script."""
    visai_timeout_s: float = Field(default=20.0, gt=0)
    pathumma_model: str = "nectec/Pathumma-stt-th-fastconformer-rnnt-large"
    """Hugging Face id or a local .nemo path, for stt=pathumma."""
    typhoon_model: str = "typhoon-ai/typhoon-asr-realtime"
    """Hugging Face id (formerly scb10x/typhoon-asr-realtime), or a local .nemo path, for stt=typhoon."""
    typhoon_device: Literal["cpu", "cuda"] = "cpu"
    """The device for either NeMo model (pathumma or typhoon): cpu (default), or cuda with `cuda_uuid` naming one
    allowed GPU. Ordinals such as cuda:1 are refused."""
    cuda_uuid: str | None = None
    """MEDX_VOICE_CUDA_UUID: the full physical UUID (GPU-xxxxxxxx-xxxx-...) of GPU 0, 1 or 2. Never GPU 3."""
    openthai_url: str = "ws://127.0.0.1:18081/v1/live"
    """The OpenThai2.0-ASR-Streaming reference server, run on a machine we control."""
    local_only_allowlist: Annotated[list[str], NoDecode] = []
    """MEDX_VOICE_LOCAL_ONLY_ALLOWLIST: comma-separated base URLs of machines we control. A local_only session runs
    only if its LiveKit URLs and the backend URL match, and a network ASR (VISAI, OpenThai) gets its audio only if its URL
    matches. Empty: every local_only session is refused (fail closed)."""
    openthai_latency_ms: int = 560
    partial_interval_s: float = Field(default=0.6, gt=0)
    """Chunked STT: re-transcribe the open utterance this often for partials."""
    endpoint_silence_s: float = Field(default=0.8, gt=0)
    """Silence that ends an utterance."""
    turn_silence_s: float = Field(default=1.5, gt=0)
    """Silence after a final that ends the patient's turn."""
    vad_threshold: float = Field(default=0.015, gt=0)
    """RMS (0-1) above which a 20 ms frame counts as speech."""

    # ---------------------------------------------------------------- TTS
    tts: TtsProvider = "auto"
    """auto: Paxa when allowed and keyed, else prompt files, else text only."""
    prompts_dir: Path = VOICE_ROOT / "prompts"

    # ---------------------------------------------------------------- Paxa (synthetic external_allowed sessions only)
    paxa_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("PAXA_API_KEY", "MEDX_VOICE_PAXA_API_KEY")
    )
    paxa_base_url: str = "https://api.paxalabs.com"
    paxa_allowed_hosts: Annotated[list[str], NoDecode] = ["api.paxalabs.com"]
    """The only hosts `paxa_base_url` may name (https only). Checked before any request carries the key."""
    paxa_tts_model: str = "paxa-tts-flash-v2"
    paxa_voice: str = "nomyen"  # female, matching the prompts' female register (ดิฉัน / ค่ะ)
    paxa_stt_model: str = "paxa-stt-lite-v1-preview"

    @field_validator("service_token", "paxa_api_key", "visai_api_key", "cuda_uuid", mode="before")
    @classmethod
    def _empty_is_unset(cls, v: object) -> object:
        """An empty variable (e.g. `PAXA_API_KEY=` in .env) means "not set", never an empty key."""
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("local_only_allowlist", "paxa_allowed_hosts", mode="before")
    @classmethod
    def _split_list(cls, v: object) -> object:
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        return v


class LiveKitSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEDX_LIVEKIT_",
        env_file=(REPO_ROOT / ".env", ".env"),
        extra="ignore",
    )

    url: str = "ws://localhost:7880"
    api_key: SecretStr | None = None
    api_secret: SecretStr | None = None


def nemo_model(settings: VoiceSettings) -> str:
    """The NeMo model for the configured STT (pathumma or typhoon)."""
    return settings.pathumma_model if settings.stt == "pathumma" else settings.typhoon_model
