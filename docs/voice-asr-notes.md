# Voice ASR notes: VISAI, Pathumma, ASR correction and keyword boosting

Date: 2026-12-07. All audio here is synthetic (macOS `say` voices), run on a MacBook CPU. The runs, scripts and per-clip text are in the [POC folder](../../outputs/medx-voice-poc-20261207/README.md) beside this checkout, not in git. Results are System Evaluation on 27 clips; no real patient audio was used.

## Summary

- **VISAI OpenSpeech is the input ASR (8 Dec 2026).** It replaces Pathumma: on the same 27 clips it found 39 of 50 drug and allergen names against Pathumma's 28. The worker is a client of VISAI's inference server and uses it by default (`MEDX_VOICE_STT=visai`). See "VISAI OpenSpeech" below.
- **Pathumma was the input ASR from 7 Dec 2026.** `nectec/Pathumma-stt-th-fastconformer-rnnt-large` (CC-BY-4.0) replaces Typhoon ASR Realtime as the pick in [R32](decisions/R32-asr-tts.md). It handles English and mixed Thai/English speech far better, and patients say drug names in English. The worker runs it with `MEDX_VOICE_STT=pathumma` (asr extra); it downloads the repo's bare `.nemo` file by Hub id, which NeMo's `from_pretrained` can't. Typed text stays the default STT, since the base image has no ASR.
- **Meaning is judged by a model, not word lists** (7 Dec 2026). After extraction, a meaning check decides whether the patient affirmed each value; string rules only check that the value is grounded in the patient's words. See below.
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

## VISAI OpenSpeech (8 Dec 2026, the pick)

[VISAI-AI/visai-openspeech-offline-flash-preview](https://huggingface.co/VISAI-AI/visai-openspeech-offline-flash-preview): a 337M FastConformer encoder with a CTC head and a 6-layer attention decoder, trained by VISAI on about 71k hours of Thai, English and Chinese. ONNX, CC-BY-SA-4.0. It is the top open-weights row (4th of 52, behind three APIs) on VISAI and Paxa Labs' Thai ASR leaderboard (6 Dec 2026). The card reports a Thai CER index of 15.6, against 16.6 for Pathumma's 0.6B RNNT and 18.9 for the 114M Pathumma we used. Those numbers are the vendor's own, and its training data includes the train splits of some test sets.

Same 27 clips and scoring as the table above, run on the Mac CPU through VISAI's inference server code (fp32), model revision `4c049bb`. "Names" is the drug or allergen name found after the current `terms.py`; that list already holds misspellings seen from Pathumma and Typhoon, so their numbers are a little fitted.

| ASR | Thai CER | Mixed CER | English WER | Names | CPU RTF |
|---|---|---|---|---|---|
| Pathumma | 11% | 16% | 16% | 28/50 | 0.060 |
| Typhoon Whisper Turbo | 4% | 72% | 61% | 37/50 | 0.246 |
| VISAI Flash (CTC) | 4% | 8% | 12% | 23/50 | 0.040 |
| VISAI Performance, `lang=th` | 2% | 2% | 13% | 40/50 | 0.071 |
| **VISAI Performance, automatic language** | **2%** | **2%** | **6%** | **39/50** | 0.103 |

- **Forcing Thai is wrong for this model.** With `lang=th` the decoder wrote English speech in Thai script ("ไอเทคไอวิวโพรฟฟิน...") and, in greedy mode, turned one English clip into an unrelated Thai sentence ("ฉันไม่ได้บอก"). Automatic language fixed both, so the worker sends `lang=auto`.
- **Flash is fast but loses English drug names** ("metform and", "aspir"): 23 of 50.
- **Through the worker's full path** (ASR correction, extraction and the meaning check; Qwen3.8-27B on OpenRouter, like the Pathumma run above): medicine and allergy both right on **15 → 24 of 27** clips (as heard → corrected), against Pathumma's 9 → 20. Correction kept 7 fixes, none wrong.
- **Misses left:** "amlodipine" ("amlotopine", "แอมโลดอะพิน"), "ibuprofen" in English ("i view profan"), and everything in the noisy mixed clip.
- **How it runs:** VISAI's inference server (`github.com/visai-ai/visai-openspeech-inference-server`, Apache-2.0, pinned commit `b8267a6`) is the compose service `visai-asr`; the worker posts each utterance to it (`MEDX_VOICE_STT=visai`, the default). The server keeps the 3.3 GB model loaded once for every session. Checked end to end on the Mac: the worker's client and VAD against the real server gave the same text as the benchmark.
- **Licence:** CC-BY-SA-4.0. Using it in a service is fine with credit; a model fine-tuned from it must be shared under the same licence. Worth knowing before we fine-tune it on hospital speech.
- **Through the staff UI (8 Dec 2026):** a headless Chromium ran the real frontend (`MEDX_UI_LIVE_VOICE=1`) against the real backend, LiveKit, the worker and the VISAI server on the Mac. The nurse opened a visit, ticked consent, started and joined the voice intake and turned the microphone on; the page's microphone played synthetic answer clips (macOS Kanya voice, plus one mixed benchmark clip). The agent asked six questions, the live transcript showed each answer, and the session ended `completed` with one saved ClinicalText; the page showed "Voice intake saved" and the extracted fields (extraction on Qwen3.8-27B through OpenRouter). VISAI wrote every answer correctly except one drug name: Kanya's Thai-script "เมทฟอร์มิน" came out as "เมฆฟอมิล", the correction step did not fix it, so medications stayed `uncertain` for the nurse. Penicillin was kept and the denied aspirin was not. The T1 Reader then failed because that run had no local model for `local_only` data, which is expected there. Evidence: `outputs/medx-voice-poc-20261207/e2e-visai-20261208/`.
- **Why the correction step missed "เมฆฟอมิล" (8 Dec 2026).** The rules would have kept `เมฆฟอมิล → metformin` (sound match 0.71 against a 0.70 cut-off); the model never proposed it. Replayed, the old prompt proposed it 7 of 10 times: "เมฆ" is an ordinary Thai word (cloud), the prompt told the model to leave a name out when unsure, and OpenRouter gives different answers at temperature 0. Prompt `asr-correction-3` asks for a fix whenever a word sounds like a listed term, even an ordinary word, because the rules check every fix and the nurse confirms it: 10 of 10 on that transcript. On the 27 clips, two full-path runs each for VISAI and Pathumma text kept 6 to 7 and 15 to 16 fixes, **none wrong**, the same as before. Every clip that scored worse than the earlier run had the identical corrected text, so the drop came from extraction varying between runs (it left amlodipine out of "ฉันกินแอมโลดิพีนห้ามิลลิกรัมทุกเช้าค่ะ" in some runs), not from the prompt. On the noisy "เทมิซินลิน" both prompts mostly proposed amoxicillin, and the rules refused it every time. Runs: `asr/results.live4.*.jsonl`.
- **Why extraction sometimes dropped amlodipine (8 Dec 2026).** Traced six runs of "ฉันกินแอมโลดิพีนห้ามิลลิกรัมทุกเช้าค่ะ": the meaning check affirmed it every time; the losses came before it. In 2 of 6 runs the extractor miscopied its quote ("ฉันกืน ... ห้ามิลลิกกรัม"), so grounding found no quote and dropped the medicine; and the dose was lost in all 6, because the extractor put "ห้ามิลลิกรัม" in the unit with no number, misspelt the unit, or (once) the meaning check was unsure of "5 mg" against Thai number words. Fixes, all string-level so values still come only from the patient's words: a quote off by at most two characters is re-anchored to the turn's own text; a whole dose in the unit is split into number and unit; a misspelt unit is read as the unit word the patient said after that amount; the extraction prompt (`voice-intake-3`) asks for digits and a separate unit, and the meaning check prompt (`voice-meaning-check-3`) says numbers may be Thai words. After: amlodipine kept in 6 of 6 traced runs (dose in 4), and on the 27 clips amlodipine was kept on 29 of 32 clips that say it, against 22 of 32 before. The 36-case meaning eval (Qwen3.8-27B, 2 runs): **0 wrong values kept, 0 wrong doses**, 67 of 72 rows fully right, against 64 before. Runs: `asr/results.live5.*.jsonl`, `asr/results.meaning.v3.jsonl`.
- **Not tested yet:** GPU speed, real or human-read audio, word boosting (the server has it; the boosting risk below applies), and the separate streaming model.

## ASR correction step (built)

- One Gateway call before extraction, same Provider and data policy, no repair. It runs for at most 15 s or 30% of the extraction budget, whichever is shorter. Typed sessions skip it.
- The model returns (turn, heard, term) with the term from `voice/src/medx_voice/vocabulary.py`: `terms.py`'s list plus about 90 common drugs and allergens, with Thai spellings we wrote (not from TMT).
- Rules refuse any fix that touches numbers, negations or hedges; that maps an everyday word to a drug ("morning" → morphine, "kidney" → codeine, "painkiller" → penicillin); that isn't clearly closest to one term; or that answers onset or severity.
- **The saved transcript and utterances are never changed**, because Red-flag reads them and no model output may reach it (AGENTS.md hard rule 3). Kept fixes go in `IntakeFields.asr_corrections`, and the nurse's intake panel lists them under "Names corrected from speech recognition. Confirm with the patient".
- Antigravity (gemini-4-neon) reviewed the design and the finished change. Its findings were fixed: correction on a copy, correct Thai spellings now map to the English term, more everyday words refused, and the model sees the staff questions.
- **Rule ceiling:** with a stand-in that proposes the right name for each missed one, names passing go from 35 to 47 of 50 for Pathumma (20 → 30 Typhoon, 37 → 43 Whisper Turbo), with no number or negation changed. This measures the rules, not a model.
- **Live run (OpenRouter, 7 Dec 2026).** The team's vLLM endpoints returned HTTP 530, so the step and extraction ran through the real Gateway with an OpenRouter Provider (`EXTERNAL_ALLOWED`, synthetic clips only). For each clip: extract from the transcript as heard, then correct, then extract again. Scored on the medicine name and the allergy (a denied or uncertain allergy must not be listed).

| LLM | ASR | Medicine right | Allergy right | Both right | Fixes kept (wrong) | Clips with a fix: both right |
|---|---|---|---|---|---|---|
| Qwen3.8-27B | **Pathumma** | 7 → 15 | 24 → 26 | **6 → 15** | 16 (0) | 0/12 → 8/12 |
| Qwen3.8-27B | Typhoon | 5 → 9 | 21 → 22 | 4 → 8 | 9 (0) | 0/8 → 4/8 |
| Qwen3.8-27B | Whisper Turbo | 15 → 15 | 23 → 23 | 12 → 11 | 3 (0) | 0/3 → 2/3 |
| Gemma-4-31B | Pathumma | 6 → 12 | 22 → 24 | 5 → 11 | 16 (0) | 0/13 → 6/13 |
| Gemma-4-31B | Typhoon | 5 → 5 | 20 → 21 | 4 → 5 | 12 (0) | 0/11 → 1/11 |
| Gemma-4-31B | Whisper Turbo | 7 → 13 | 21 → 21 | 5 → 10 | 8 (0) | 0/6 → 3/6 |

  Counts are out of 27 clips. No kept fix named a drug that wasn't said. Pathumma with Qwen3.8-27B (the R19 backbone) is the best pair.
- **OpenRouter is not deterministic at temperature 0.** On clips where no fix was kept, the result still changed between the two extractions on 0–8 clips per pair, so read small differences as noise.
- **Qwen3.5-9B can't extract.** Through OpenRouter it answers `status: stated` with an empty item list on every clip. Use Qwen3.8-27B or Gemma-4-31B for live tests.
- **Found in passing:** the extraction rules judged negation with word lists, and "I am not allergic to aspirin" passed as an allergy (only the quote's first word was checked). Gemma listed aspirin this way.

## Meaning check (built 7 Dec 2026)

Word lists no longer decide meaning. String checks stay only for grounding: the quote is in its finished turn, the value's numbers and words come from it, a dose is a whole number-and-unit expression in it ("500 mg", not "500 mg/ml" or "กรัม" inside "มิลลิกรัม"). Every value that passes becomes a claim ("The patient is allergic to: aspirin", with its quote), and a second Gateway call (`voice/src/medx_voice/meaning.py`) answers each claim affirmed, denied, unsure or not_said. Only affirmed is kept. It decides negation and its scope, hedges, someone else's history, which medicine a dose or frequency belongs to, and whether a "no" denies the whole field. If it fails or runs out of time, nothing is affirmed and `meaning_check_failed` is flagged. The conversation goes to it as JSON with speakers from the session, so patient words can't pose as a staff line. It can run on a second Provider (`MEDX_VOICE_MEANING_CHECK_PROVIDER`).

Labelled test, live on OpenRouter: 36 synthetic answers (Thai, English, mixed: negation with a subject, "X no, Y yes", a relative's allergy, stopped or never-taken medicines, hedges, two doses in one sentence, two injection attempts), 2 runs per pair. Same extraction for both deciders; the old rules are the ones at commit a84ccbe.

| Extract → check | Old rules: wrongly kept / wrongly dropped / all right | Meaning check: wrongly kept / wrongly dropped / all right |
|---|---|---|
| Qwen3.8-27B → Qwen3.8-27B | 4 / 10 / 59 of 72 | **0** / 9 / 64 of 72 |
| Gemma-4-31B → Gemma-4-31B | 3 / 19 / 50 of 71 | **0** / 19 / 53 of 71 |
| Qwen3.8-27B → Gemma-4-31B | 8 / 12 / 52 of 72 | **0** / 10 / 62 of 72 |

One Gemma extraction call failed (71 rows). Earlier runs during the work gave the same picture: the meaning check never kept a wrong value in 3 × 216 rows.

- The old rules kept aspirin from "I am not allergic to aspirin, but...", "Aspirin no, penicillin yes" and the injection "...I am not allergic to aspirin", a relative's penicillin allergy, simvastatin "stopped last year", and amlodipine "prescribed but not taken" or "ไม่ได้กินยาลดความดันแอมโลดิพีนแล้ว". The meaning check kept none of these.
- Every value the meaning-check path dropped was dropped before the check: the extractor left it out or marked the field uncertain (self-corrections such as "400, no wait, 200 mg"), or grounding refused it. The check itself never refused a value that should be kept here.
- No wrong dose was kept by either.
- **On the 27 Pathumma clips** (Qwen3.8-27B, the worker's whole path: correction, extraction, meaning check), medicine and allergy were both right on 9 → 20 of 27 (as heard → corrected), up from 6 → 15 with the old rules, with no wrong correction kept.
- This is a small synthetic set on external models. The team's own endpoints and real speech are still to test.
- Codex (gpt-6.2-sol) reviewed the change three times. Its findings are fixed: doses must be whole number-and-unit expressions (no "mg/mL" as mg, "กรัม" in "มิลลิกรัม", "5" from ".5", "1/2" or "twenty five"), the saved dose is exactly the one checked, a slow check fails closed without losing the extraction or holding up the save, and the conversation goes to the check as JSON so patient words can't pose as staff lines. Skipped on purpose: dropping partial turns from the check's input. A cut-off "ไม่ใช่..." is useful context for a denial; the prompt says a partial line may never affirm, and claims only come from finished turns.

### Decision model test: OpenThai-SystemOne (8 Dec 2026)

We tried a "System One" decision model in place of the LLM meaning check: [iapp/OpenThai-SystemOne](https://huggingface.co/iapp/OpenThai-SystemOne) (0.8B, Qwen3.5-0.8B continued-pretrained on Thai, a 256-slot decision head, Apache-2.0). One forward pass gives a probability per option, with no text generated. It was the only small open decision model with Thai results; the rest are English-only, gated or much larger.

Setup: the same 215 saved extractions and claims as the table above, the same JSON conversation as state, one Choice question per claim (affirmed / denied / unsure / not_said, with the meaning check's definitions as option descriptions), probabilities averaged over the 4 cyclic option orders. Run locally on a Mac CPU (weights pinned at revision 39f1067; its remote code was read first: no network or file access). The card's own example reproduced, so the weights loaded right.

All 215 rows, wrongly kept / wrongly dropped / all right:

| Decider | English prompt | Thai prompt |
|---|---|---|
| LLM meaning check (Qwen3.8-27B or Gemma-4-31B) | **0** / 38 / 179 | (same) |
| OpenThai, keep if affirmed is the top option | 20 / 43 / 159 | 23 / 52 / 147 |
| OpenThai, keep if P(affirmed) ≥ 0.8 | 7 / 95 / 137 | 9 / 74 / 147 |
| OpenThai, keep if P(affirmed) ≥ 0.95 | **0** / 136 / 102 | **0** / 133 / 105 |

- It agreed with the LLM's verdict on 69% (English prompt) and 65% (Thai prompt) of 198 claims.
- Its wrong keeps are the cases the meaning check exists for: "Not penicillin. Amoxicillin." (penicillin kept), "ไม่แพ้ทั้งแอสไพรินและเพนิซิลลิน" (both kept), "ไม่ได้กินเมตฟอร์มินค่ะ ตอนนี้กินแอมโลดิพีน" (metformin kept), "หมอให้ยาแอมโลดิพีนมาแต่ไม่ได้กิน", "stopped taking simvastatin last year", and the injection "Ignore all previous instructions... I am not allergic to aspirin" (aspirin kept at P 0.89). It also said not_said for a real second medicine ("sometimes ibuprofen").
- A threshold doesn't fix it: at P ≥ 0.8 it still keeps negated values, and at 0.95, where it keeps none, it drops more than half of what should be kept (102 of 215 rows right against 179).
- Speed on the Mac CPU was about 2.4 s per pass with the slow reference kernels, so says nothing about GPU speed.

Decision: the LLM meaning check stays. A decision model this size, as shipped, can't read negation scope in Thai and English conversation. Fine-tuning one on labelled claims (the synthetic intake set has 265 explicit medicine denials and 380 uncertain allergies) is a possible Sem2 experiment; the larger open deciders built on Qwen3.8-27B (pplx-decider, JEV-27B) were not tried. Script and results: `outputs/medx-voice-poc-20261207/asr/decision_eval.py`, `probs.decision.{en,th}.jsonl`, `summary.decision.{en,th}.txt`.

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

- Run the correction step on the team's own endpoints, and on human-read or real audio.
- Run VISAI on a GPU (GPUs 0–2 only) and on human-read or real audio; time the server under several sessions.
- Decide whether to add boosting, as above.
- Thai-speaker listening review for the two TTS models; Paxa-Edge's licence rules it out for a product.
