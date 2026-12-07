# Voice ASR notes: Pathumma, ASR correction and keyword boosting

Date: 2026-12-07. All audio here is synthetic (macOS `say` voices), run on a MacBook CPU. The runs, scripts and per-clip text are in the [POC folder](../../outputs/medx-voice-poc-20261207/README.md) beside this checkout, not in git. Results are System Evaluation on 27 clips; no real patient audio was used.

## Summary

- **Pathumma is the input ASR.** `nectec/Pathumma-stt-th-fastconformer-rnnt-large` (CC-BY-4.0) replaces Typhoon ASR Realtime as the pick in [R32](decisions/R32-asr-tts.md). It handles English and mixed Thai/English speech far better, and patients say drug names in English. The worker can already load it: set `MEDX_VOICE_TYPHOON_MODEL` to the downloaded `.nemo` file (the Hub id doesn't load with `from_pretrained`). The default has not been switched yet.
- **An ASR correction step is built** (`voice/src/medx_voice/correction.py`, contract 1.13.0). Before extraction, the LLM proposes fixes for misheard medicine names, and rules decide which to keep. Extraction reads a corrected copy; the saved transcript stays as heard. See [the voice README](../voice/README.md#asr-correction-7-dec-2026).
- **Keyword boosting is researched, not built.** NeMo's phrase boosting helps Pathumma (28 → 36 of 50 names) but makes Typhoon worse, and it can put a drug the patient never said into the saved transcript. See below.
- **TTS:** Kokoro-Thai v1 (Apache-2.0) and Wayu-Paxa-TTS-Edge (weights CC-BY-NC) were rendered for listening. Both share one text frontend with the same three faults.

## ASR comparison

The 27 clips come from the 23 Nov 2026 pilot fixtures (Thai, mixed and English answers with drug names, doses and allergies; 3 with noise). "Names passing" means the drug or allergen name passes the extraction rule (`intake.value_supported`) against the ASR text after `terms.py`, before the misspellings below were added to `terms.py`.

| ASR | Thai CER | Mixed CER | English WER | Names passing | CPU RTF |
|---|---|---|---|---|---|
| Typhoon ASR Realtime | 5% | 39% | 98% | 7/50 | 0.065 |
| **Pathumma** | 11% | **16%** | **16%** | **27/50** | 0.060 |
| Typhoon Whisper Turbo | 4% | 72% | 61% | 21/50 | 0.246 |

- **Typhoon** turns English into Thai-script noise ("I take metformin five hundred milligrams" → "เทค Max Forment Findred Malligams").
- **Pathumma** writes English in Latin script and numbers as digits. Its Thai CER is overstated: digits and Latin drug names are correct but count as errors against Thai-word references.
- **Whisper Turbo** is best on pure Thai but drops English segments silently (a whole dose disappeared in one clip), loops on 2 clips and is about 4× slower on CPU.
- **All three misspell drug names** ("เพนิซินลิน", "แอมโลดิพิน", "med foreman", "asprin"). The ones seen were added to `terms.py`, so later "before" numbers are fitted to these clips.

## ASR correction step (built)

- One Gateway call before extraction, same Provider and data policy, no repair. It runs for at most 15 s or 30% of the extraction budget, whichever is shorter. Typed sessions skip it.
- The model returns (turn, heard, term) with the term from `voice/src/medx_voice/vocabulary.py`: `terms.py`'s list plus about 90 common drugs and allergens, with Thai spellings we wrote (not from TMT).
- Rules refuse any fix that touches numbers, negations or hedges; that maps an everyday word to a drug ("morning" → morphine, "kidney" → codeine, "painkiller" → penicillin); that isn't clearly closest to one term; or that answers onset or severity.
- **The saved transcript and utterances are never changed**, because Red-flag reads them and no model output may reach it (AGENTS.md hard rule 3). Kept fixes go in `IntakeFields.asr_corrections`, and the nurse's intake panel lists them under "Names corrected from speech recognition. Confirm with the patient".
- Antigravity (gemini-4-neon) reviewed the design and the finished change. Its findings were fixed: correction on a copy, correct Thai spellings now map to the English term, more everyday words refused, and the model sees the staff questions.
- **Rule ceiling:** with a stand-in that proposes the right name for each missed one, names passing go from 35 to 47 of 50 for Pathumma (20 → 30 Typhoon, 37 → 43 Whisper Turbo), with no number or negation changed. This measures the rules, not a model.
- **Not yet run with a live model.** The team's Qwen and Gemma endpoints returned HTTP 530 on 7 Dec 2026.

## Keyword boosting (notes, not built)

NeMo 2.7.3 has GPU phrase boosting (GPU-PB, [TurboBias, arXiv 2508.07014](https://arxiv.org/abs/2508.07014v2); [NeMo docs](https://docs.nvidia.com/nemo/speech/latest/asr/asr_customization/word_boosting.html)). During greedy RNN-T decoding it adds a bonus to tokens that continue a listed phrase. We boosted the 108 vocabulary names (English plus our Thai spellings) at several strengths (`boosting_tree_alpha`; `context_score` 1, `depth_scaling` 2). "Names never said" are vocabulary names in the output that were not in the reference.

| ASR | Boost | Error rate | Names found | Names never said |
|---|---|---|---|---|
| Pathumma | none | 14.6% | 28/50 | 0 |
| Pathumma | 1 | 13.8% | 36/50 | 1 |
| Pathumma | 2 | 25.2% | 37/50 | 9 |
| **Pathumma, names plus dose units** | **1** | **12.9%** | **36/50** | **0** |
| Typhoon | none | 25.9% | 18/50 | 2 |
| Typhoon | 1 | 27.4% | 20/50 | 19 |

- **Pathumma gains at strength 1**, with no change in speed and no number or negation changed.
- **It can invent a drug.** At strength 1, "metformin five hundred milligrams" became "metformin five hundred morphines". Boosting the dose units too (milligram(s), mg, gram(s), tablet(s), มิลลิกรัม, กรัม, เม็ด) removed that case. Above strength 1 invented names return.
- **Typhoon gets worse.** The boost forces its Thai-sounding English into long drug names nobody said. Don't boost Typhoon.
- **It stacks with the correction step:** boosting raises the starting point (35 → 38 of 50 passing); both reach 47.
- **The risk:** a boosted word is the transcript itself. It is saved as heard, Red-flag and the nurse read it, and the `[ASR: ...]` original shows the boosted text too, so an invented "morphine" can't be told from a spoken one. The correction step never has this problem.

If we add it: behind a setting, off by default, Pathumma only, strength 1, names plus units, and only after counting invented names on human-read or real audio.

Not tested: CTC-WS word spotting ([arXiv 2406.07096](https://arxiv.org/abs/2406.07096v1)) needs a CTC head, which neither model has. Whisper word-list prompts (and faster-whisper `hotwords`) fit poorly, since Whisper's prompt was trained on previous text ([arXiv 2502.11572](https://arxiv.org/html/2502.11572v2)).

## TTS for listening

| Model | Licence | CPU RTF | Notes |
|---|---|---|---|
| `kunato/wayu-kokoro-thai-v1` | Apache-2.0 | 0.18 (onnxruntime) | Usable for a product |
| `wayu-ai/wayu-paxa-tts-edge` | Weights CC-BY-NC-4.0, code Apache-2.0 | 0.11 (torch) | Non-commercial weights: research and demos only |

Both use the same text frontend, so both read "mg" as "em-gee", drop a syllable from Thai-script "พาราเซตามอล" and read "140/90" with ทับ. We write the read-back text, so expand units, write drug names in English and avoid slashes before synthesis. Listening reels are in the POC folder.

## Open

- Run the correction step with a live model on these clips, and on human-read or real audio.
- Switch the worker's default ASR to Pathumma (configuration only).
- Decide whether to add boosting, as above.
- Thai-speaker listening review for the two TTS models; Paxa-Edge's licence rules it out for a product.
