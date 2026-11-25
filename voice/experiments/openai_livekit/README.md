# MedX OpenAI and LiveKit experiment

The lab replays invented Thai, English and code-switched utterances through OpenAI. Two LiveKit SDK participants exchange mic and reply tracks on a dedicated loopback server. The four-field tool records medication, dose, allergen and polarity in memory. Results are a system evaluation with a synthetic tool contract. MedX's intake worker, backend, patient records and Case Graph are outside this experiment.

## API choices

| Arm | Implementation and purpose |
| --- | --- |
| `stt-mini` | `gpt-4o-mini-transcribe`, a legacy file baseline with automatic language detection on mixed clips |
| `stt-transcribe` | `gpt-transcribe` on completed files with Thai and English language hints for mixed clips |
| `stt-live` | `gpt-live-transcribe` streamed at playback speed with local Silero VAD, partials and final transcripts |
| `tts-marin`, `tts-cedar` | `gpt-4o-mini-tts` speech endpoint, two voices, identical source text |
| `tts-realtime` | `gpt-realtime-2.1-mini` given text with a verbatim readback instruction, recording generated audio and its provider transcript |
| `typed` | GPT-6 Luna via the Responses API and LiveKit function tools, with the exact scripted text as a reference input |
| `cascade` | Room audio → Silero VAD and `gpt-transcribe` → the same Responses tool agent → Marin via `gpt-4o-mini-tts` → remote audio |
| `realtime` | Room audio ↔ `gpt-realtime-2.1-mini` via the OpenAI Realtime plugin, with server VAD and the same local tool |
| `duplex` | Room audio ↔ `gpt-live-1.1` via the direct plugin, with GPT-6 Luna as its Responses delegation model |

The [OpenAI API product page](https://openai.com/api/) highlights models, voice, Responses and the Agents SDK. The [agent catalog](https://developers.openai.com/api/docs/guides/agents) also documents a managed Agents API. This lab uses LiveKit to orchestrate rooms and tool execution and uses Responses for the text model and GPT-Live delegation. Managed sessions, hosted tools, translation, vision and video are candidates for separate tests.

OpenAI recommends Realtime 2.1 mini for new speech generation integrations. The tested Speech API model ends service on 6 January 2027 and the legacy mini transcription model on 26 February 2027. A prompted Realtime readback can change wording, so compare recordings of drug names, numbers and negation before choosing it for fixed prompts. [OpenAI deprecations](https://developers.openai.com/api/docs/deprecations) · [Speech endpoint](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create) · [LiveKit OpenAI integration](https://docs.livekit.io/agents/integrations/openai/)

## Six-day plan

Dates use Asia/Bangkok. The phase ceilings sum to $40, leaving $10 of the $50 budget in reserve. The pilot exercised subsets of ASR, noise and room comparisons on 23 November. Use the remaining days for additional evidence and keep the confirmatory fixtures out of prompt iteration.

| Date | Phase and ceiling | Comparison |
| --- | --- | --- |
| 23 Nov | Smoke · $2 | One Thai, English and mixed script. Verify endpoints and room audio in both directions. |
| 24 Nov | ASR · $4 | Nine development scripts across three ASR modes and their oracle typed reference. Run each ASR transcript through the same fixed tool agent. |
| 25 Nov | TTS · $4 | Blind-listen to the three TTS arms on the development scripts. Log drug, number, negation and language errors with the run and clip IDs. |
| 26 Nov | Dialogue · $10 | Paired typed, cascade, Realtime and GPT-Live runs. Compare critical facts, first audible response, tool timing and one-to-one tool completion. |
| 27 Nov | Stress · $9 | Replay noisy pairs, inspect failures, and freeze instructions and chosen arms. Add manual overlap and long-pause probes if measuring interruption behavior. |
| 28 Nov | Confirm · $11 | Replay the twelve separate held-out script families. Report paired counts by language and condition, failures, latency and usage. |

The ledger reserves funds before each experiment. It preserves reservations after timeouts or aborted runs and shares its cap across this checkout's output paths. Reservations are intentionally above anticipated short-call usage. They are a run-control budget estimate. Use the OpenAI Usage Dashboard to reconcile billed spend. Provider-side spend enforcement, if enabled, can lag tracked usage. [OpenAI pricing](https://developers.openai.com/api/docs/pricing) · [Project spend controls](https://help.openai.com/en/articles/9186755-managing-your-work-in-the-api-platform-with-projects)

## Run locally

From `medx/voice`, with Python 3.12 selected by `uv`, macOS `say` (Kanya and Samantha), `ffmpeg`, and an exported `OPENAI_API_KEY`. The two pinned plugins are added to the run environment and the MedX package and lockfile are unaffected.

For the room arms, start a dedicated server on ports 17880–17882. The credentials below are for this loopback server.

```sh
export MEDX_LAB_LIVEKIT_KEY=medx-lab
export MEDX_LAB_LIVEKIT_SECRET=isolated-local-medx-synthetic-lab-secret

docker run --rm -d --name medx-openai-lab \
  -p 127.0.0.1:17880:17880 -p 127.0.0.1:17881:17881 -p 127.0.0.1:17882:17882/udp \
  -e LIVEKIT_CONFIG="$(cat <<EOF_CONFIG
port: 17880
rtc:
  tcp_port: 17881
  udp_port: 17882
  use_external_ip: false
room:
  auto_create: true
keys:
  ${MEDX_LAB_LIVEKIT_KEY}: ${MEDX_LAB_LIVEKIT_SECRET}
EOF_CONFIG
)" \
  livekit/livekit-server@sha256:25cd902de7cacbd5f1f779f6a6ac1eae20ba8f56b0935934ce6b0ab80d1e3d20 \
  --bind 0.0.0.0 --node-ip 127.0.0.1
```

```sh
lab() {
  uv run --locked --with livekit-plugins-openai==1.8.11 \
    --with livekit-plugins-silero==1.8.11 python experiments/openai_livekit/run.py "$@"
}

lab --fixtures-only
lab --modes stt-transcribe tts-realtime typed cascade realtime duplex
lab --execute --phase asr --split dev --score-asr-facts --modes stt-mini stt-transcribe stt-live
lab --execute --phase tts --split dev --modes tts-marin tts-cedar tts-realtime
lab --execute --phase dialogue --split dev --modes typed cascade realtime duplex
lab --execute --phase stress --split dev --variant noise --modes cascade realtime duplex
lab --execute --phase stress --case en-dose --modes cascade realtime duplex --barge-in --repeat 2
lab --execute --phase stress --case en-dose --modes cascade realtime duplex --mid-pause
lab --phase confirm --split holdout --modes typed cascade realtime duplex
```

The last command previews the held-out run. Add `--execute` after freezing the configuration. All commands without `--execute` are local. `--case ID` narrows a run within a split. `--repeat 2` or `3` adds replications. Stop the local server with `docker stop medx-openai-lab`.

## Read results

Each run writes a `results.jsonl` and any returned WAVs to the shared workspace's `outputs/medx-openai-livekit-20261123/` directory. A SHA-256 identifies the exact input fixture. `noise` adds deterministic random noise to the original PCM. The code-switched inputs splice two macOS speakers. The fixture speaker and synthetic recording method limit what the results say about real Thai speakers.

```sh
uv run --locked python experiments/openai_livekit/summarize.py \
  ../../outputs/medx-openai-livekit-20261123/202*/results.jsonl
```

- **ASR** uses raw English WER and Thai or mixed CER, case-folded with punctuation removed. Spoken number words and printed digits can count as different even when the dose is correct. Use the paired tool score to detect changes in meaning.
- **Tool** scores require exactly one call with the expected medication, dose in milligrams, allergen and polarity. Compare the typed reference and the transcript passed to the same Responses agent before attributing a mismatch to ASR.
- **TTS** records first-audio latency and waveform. The Realtime self-transcript is for inspection. Listen to the waveform for pronunciation, exact wording and intelligibility.
- **Room** times are from the sender's local playout completion to the first non-silent frame at the subscribing participant. Negative values indicate overlap. They include the local RTP path, model turn handling and any tool round-trip before first speech. A fast backchannel can precede tool completion. Use `first_tool_after_input_s` and `audible_after_tool` to see the distinction. This lab uses one audio turn per call. Multi-turn completion, interruptions, real microphone conditions and clinical fit need dedicated tests.

The English barge-in probe introduces a second turn 150 ms after the first audible reply, then checks that the second tool call records the correction. It logs the last voiced frame received during the overlap. The mid-pause probe inserts 950 ms of silence inside one utterance and records how many caller turns the agent committed.

For automated TTS readback, replace `RUN/results.jsonl` with a generated lab results path. The readback tool uses GPT-Transcribe and the same fact scorer, and reserves its calls under the TTS phase.

```sh
uv run --locked --with livekit-plugins-openai==1.8.11 --with livekit-plugins-silero==1.8.11 \
  python experiments/openai_livekit/verify_tts.py RUN/results.jsonl --execute
```
