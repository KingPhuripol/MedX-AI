# R32: Thai ASR / TTS pick for the Voice Agent

Date: 2026-11-12. Basis: published evidence only, no benchmark run. Anything marked **(unverified)** is not confirmed from a primary source.

## 1. Decision

**Update 2026-12-08: the STT pick is VISAI OpenSpeech.** `VISAI-AI/visai-openspeech-offline-flash-preview` (337M FastConformer encoder with a CTC head and an attention decoder, CC-BY-SA-4.0, ONNX; the top open-weights model on VISAI and Paxa Labs' Thai ASR leaderboard, 6 Dec 2026) replaces Pathumma. On the same 27 synthetic clips (decoder, beam 4, automatic language) it found 39 of 50 drug and allergen names against Pathumma's 28, with 2% CER on Thai and mixed speech and 6% WER on English. It runs in VISAI's own inference server (Apache-2.0) on a machine we control, and the worker is its client (`MEDX_VOICE_STT=visai`, now the default). CC-BY-SA-4.0 lets us use it in a service with credit; a model fine-tuned from it must be shared under the same licence. See [voice ASR notes](../voice-asr-notes.md).

**Update 2026-12-07: the STT pick is superseded.** Pathumma (`nectec/Pathumma-stt-th-fastconformer-rnnt-large`, CC-BY-4.0, local) is now the input ASR: on synthetic clips it was far better than Typhoon ASR Realtime on English and mixed speech (WER 16% vs 98% on English). The worker also has an LLM correction step for misheard drug names. Wayu-Paxa-TTS-Edge's weights turned out to be CC-BY-NC, so it can't be the product TTS; Kokoro-Thai v1 (Apache-2.0) is the local candidate. See [voice ASR notes](../voice-asr-notes.md).

| | Now (dev, no GPU, synthetic role-play) | Later (hospital audio, local) |
|---|---|---|
| **STT pick** | **Typhoon ASR Realtime** (local, CPU is enough). Bootstrap with **Paxa STT Lite** API only if the Typhoon wrapper is not ready in week 1 | Typhoon ASR Realtime, local |
| **STT fallback** | Paxa STT Lite (API) | Typhoon Whisper Turbo (per-turn, behind VAD, small GPU) |
| **TTS pick** | **Paxa TTS Flash v2** (API) | **Wayu-Paxa-TTS-Edge** (local, 82M), if the weights and licence check out |
| **TTS fallback** | A second hosted TTS with Thai (not researched; see risks) | OmniVoice only for research demos (non-commercial weights) |

Weights used: LiveKit/streaming fit and latency 30%, Thai accuracy incl. medical and code-switching 25%, local path 20%, licence/cost/GPU 15%, voice quality and options (TTS) 10%.

**STT reason.** Typhoon ASR Realtime is the only candidate that is streaming, open-weight, CPU-capable (114M params, CC-BY-4.0) and has published Thai CER (9.99 TVSpeech, 6.81 GigaSpeech2). So the same model works on a laptop now and on hospital premises later, with no data leaving. Weakness: it is tuned for Thai-dominant speech and writes English words in Thai script (e.g. "website" becomes เว็บไซต์), so "CT" or "X-ray" may come out as Thai spellings. The LLM extraction step must normalise these (a small term list). Paxa STT Lite is fast to try (OpenAI-compatible, LiveKit example exists) but is a research preview, has no published accuracy, no local weights, and in LiveKit it transcribes one finished turn at a time behind a VAD, so it is not true streaming.

**STT fallback reason.** Typhoon Whisper Turbo (0.8B, MIT) has better CER than the realtime model (6.85 / 4.79) but is offline (30 s chunks), so use it per turn after VAD. It needs a small GPU to be fast (CPU works but slow, unverified for our latency).

**TTS reason.** Paxa TTS Flash v2 has Thai/English/Mandarin voices (50 voices, mixed-language sentences), a WebSocket streaming endpoint, and an OpenAI-compatible `/v1/audio/speech`, so it plugs into LiveKit through the OpenAI plugin with a base URL change. Cost is about 10 credits per 1,000 characters (about $1 per 10k chars at pay-as-you-go), cheap for role-play. It is API-only, so it is for synthetic data only. No Thai quality benchmark, licence or data-retention terms found.

**TTS later.** Wayu-Paxa-TTS-Edge (82M, Kokoro-based, fixed Thai-English voices, on-device) reports 3.7% Thai CER. It is from the same ecosystem (Wayu Research, Paxa Labs, Typhoon). Small enough for CPU. I could not find the weights page or the licence, so this is a plan, not a confirmed option. OmniVoice (0.8B) supports Thai in its paper (CER 7.71 on FLEURS) but the pre-trained model is CC-BY-NC and no streaming is described, so it is not usable for a product and is a poor fit for a live agent.

**Typhoon TTS:** no Typhoon TTS product found. Only Typhoon2-Audio (Dec 2024, 8B speech-to-speech, not a TTS drop-in) and an Isan TTS demo.

## 2. Comparison tables

### STT

| Model | Streaming in LiveKit | Thai accuracy (published) | Code-switching | Local? | Licence / cost | GPU |
|---|---|---|---|---|---|---|
| Typhoon ASR Realtime | Streaming model (FastConformer-Transducer). No LiveKit plugin or server found, so we write a small wrapper. Chunk latency not published. | CER 9.99 TVSpeech, 6.81 GigaSpeech2, 13.87 FLEURS (raw) | Weak: Thai-dominant, English written in Thai script. No medical eval. | Yes | CC-BY-4.0 + Typhoon terms; free | Not needed (CPU default) |
| Typhoon Whisper Turbo | No (offline, 30 s chunks). Use per turn with VAD. | CER 6.85 TVSpeech, 4.79 GigaSpeech2, 10.52 FLEURS | Not stated (unverified) | Yes | MIT; free | 0.8B; GPU advised, size unverified |
| Paxa STT Lite | OpenAI-compatible endpoint and `WS /v1/stt/live`; LiveKit page says per-turn transcription with VAD | None published | Claims Thai/English/Mandarin; unverified | No (API) | Not stated; credits (8.33/min) | n/a |

Sources: [Typhoon ASR Realtime card](https://huggingface.co/scb10x/typhoon-asr-realtime), [paper with CER table](https://arxiv.org/html/2601.13044v1), [Typhoon Whisper Turbo card](https://huggingface.co/typhoon-ai/typhoon-whisper-turbo), [Paxa Labs listing](https://www.voiceaispace.com/tool/paxa-labs), [Paxa API docs](https://paxalabs.com/docs), [Paxa LiveKit page](https://paxalabs.com/docs/integrations/livekit). CER numbers are from different test sets and the vendor's own paper; they are not our domain.

Other Thai STT (Soniox, Speechmatics, Deepgram, Google) were seen in search but not evaluated: all are API-only, so they do not meet the local path. I found no better local Thai option than the Typhoon pair.

### TTS

| Model | Streaming / LiveKit | Thai quality (published) | Voices | Local? | Licence / cost | GPU |
|---|---|---|---|---|---|---|
| Paxa TTS Flash v2 | WS `/v1/tts/live`; OpenAI-compatible; LiveKit via OpenAI plugin. Note: unpunctuated Thai counts as one sentence, so playback waits for the full LLM reply. | None published | 50 voices, each Thai/EN/ZH; male/female split not verified | No (API) | Licence not stated; ~10 credits / 1k chars, free tier 100 credits | n/a |
| Wayu-Paxa-TTS-Edge | Streaming not reported; no plugin found | Thai CER 3.7%, EN 1.1%, keyword acc. 68.2% (teacher OmniVoice 72.8%) | 12 fixed voices; gender split not stated | Yes (on-device, 82M) | Not found (Kokoro base reported Apache-2.0, unverified) | Not needed (claimed) |
| OmniVoice (k2-fsa) | Not addressed; iterative decoding, RTF 0.03 on H20 | Thai CER 7.71 FLEURS; WER 3.98 on MiniMax-24 | Voice cloning and voice design (gender/age) | Yes | Code Apache-2.0, weights CC-BY-NC (no commercial) | GPU (fp16 examples; VRAM unstated) |
| Typhoon TTS | None found | n/a | n/a | n/a | n/a | n/a |

Sources: [Paxa Labs listing](https://www.voiceaispace.com/tool/paxa-labs), [Paxa API docs](https://paxalabs.com/docs), [Wayu paper (arXiv 2609.03502)](https://huggingface.co/papers/2609.03502), [OmniVoice model card](https://huggingface.co/k2-fsa/OmniVoice), [OmniVoice paper](https://arxiv.org/html/2604.00688v2), [Typhoon2-Audio](https://huggingface.co/scb10x/llama3.1-typhoon2-audio-8b-instruct). ChindaTTS Open Preview (iApp) was mentioned in search; its card was not readable, so it is unverified. "Paxa" is real (Paxa Labs, Bangkok) but I found no spec beyond its own pages.

## 3. Later sanity check (not now, after a GPU exists)

Use 15 clips, 5-15 s each, recorded by Thai speakers (2 female, 2 male, one older voice) from the synthetic role-play scripts only:

- 5 plain Thai intake answers (chief complaint, duration, allergy).
- 4 with Thai drug names and doses.
- 4 with English terms inside Thai (CT, X-ray, MRI, paracetamol, ECG).
- 2 noisy clips (ward background, phone mic).

Run STT (Typhoon Realtime, Whisper Turbo) and TTS (Wayu Edge vs Paxa) on them. Pass bar (proposed, tune with the team):

- STT: at least 90% of key terms (drug names, numbers, body parts, English terms) correct after normalisation; no clip drops an allergy or number silently.
- STT latency: final text within about 500 ms of end of speech (streaming model); Whisper Turbo within 1.5 s per turn.
- TTS: first audio under 400 ms on the target machine; 2 Thai listeners rate 8 of 10 test sentences natural and correct (including drug names); polite female and male voice available.
- End to end: turn gap (patient stops to agent speaks) under 2 s with the real LLM.

## 4. Risks / open points

- Code-switching (confirmed 2026-12-07, see [voice ASR notes](../voice-asr-notes.md)): Typhoon ASR Realtime may write "CT" or "X-ray" in Thai script. Plan a term map in the extraction step; the paper has no medical evaluation.
- Typhoon ASR Realtime has no LiveKit plugin or OpenAI-compatible server that I found, and streaming chunk latency is not published. Wrapper effort and latency are unverified. Paxa STT Lite is the stopgap.
- Paxa is a young, beta, research-preview API: no benchmarks, no licence, no retention or enterprise terms stated. The project rule needs enterprise terms for external speech services, so confirm with Paxa before any non-synthetic use.
- Wayu-Paxa-TTS-Edge weights, licence and streaming support are unconfirmed; if they fail, the local TTS path is open (OmniVoice is non-commercial). Check first.
- Hospital audio (nurse-patient, noisy, dialect) is outside every published benchmark; expect worse CER than the numbers above. GPU size is still unknown, which affects the Whisper Turbo fallback.
