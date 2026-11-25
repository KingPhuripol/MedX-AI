# MedX shared project memory

Start here when picking up work across chats or tools. The [dataset map](datasets.md) records what each task can use and what still needs collecting, joining or reviewing. This page records decisions and the current handoff.

## Project map

| Area | Reference |
| --- | --- |
| Project scope, owners and delivery | [Project wiki](https://app.notion.com/p/41f8befbcb2281aeb1adf17e4c4fddbd) and [engineering guide](../../AGENTS.md). The shared SeniorProj workspace also holds the submitted proposal under `ReportProposal/`. |
| Case Graph, Model Gateway, services and staff review | [System design](../../DESIGN.md), [Case Graph runtime decisions](../decisions/case-graph-runtime.md) and [Gateway](../../gateway/). |
| Model behaviors, backbone and training | [R24 task contracts](../R24-target-behaviours.md), [R19 backbone decision](../decisions/R19-base-model.md) and [multimodal training recipe](../decisions/multimodal-training.md). |
| Data and evaluation | [Task-by-task dataset map](datasets.md) and [benchmark wiki page](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0). |

## Decisions to carry forward

- **Chest CT encoder chosen.** Take the trained Primus 3D vision weights from NVIDIA NV-Reason-CT, freeze them, and train a connector to the selected MedX language backbone. Keep the intact NVIDIA model for comparison. Chest-volume availability and connector performance remain open. [Training recipe](../decisions/multimodal-training.md)
- **Chest X-ray starts with native 2D vision.** Compare the full NV-Reason-CXR-3B specialist on matched frontal images. A separate CXR Reader or teacher becomes an option if a reviewed performance gap warrants it. Extra 2D encoders, distillation, segmentation services and RL carry the optional tag. [Model wiki](https://app.notion.com/p/41f8befbcb2281eb87a2f7f6902deeb1)
- **Qwen3.8-27B is the selected MedX backbone** as of 23 November 2026. Gemma 4 31B-it remains the paired zero-shot reference and multimodal MedGemma 27B-it is the medical backup. The primary imaging endpoint is five-finding frontal CXR macro-F1. Reports are secondary. Reserve final patients for the final comparison. [R19](../decisions/R19-base-model.md)
- **Red-flag reads the patient's own words (synthetic-0.2, 25 November 2026).** Contract 1.6.0 lets the Red-flag Node take the raw chief complaint and intake conversation. Eight Thai/English symptom rules and a shock index join the vital-sign thresholds; model extraction is never read. This goes beyond the proposal's node table, so the team must confirm it as the D16 answer, and the clinical advisor must review the lexicon. [Runtime decisions](../decisions/case-graph-runtime.md)
- **Training starts with a gated feasibility pilot.** Use 65% Thai intake and 35% replay by sampled call if only text qualifies. Add verified CXR for the 40% Thai / 30% CXR / 30% replay pilot. The full five-family recipe waits for CT connector alignment and reviewed graph targets. Retention is measured separately, and optional distillation, DPO and GRPO each require a measured failure and a controlled comparison. [Final training recipe](../decisions/multimodal-training.md) · [Dataset recipe](datasets.md) · [Notion playbook](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0)

## Handoff · 23 November 2026

The prepared benchmark contains 33 smoke calls nested in 147 development calls. The shared workspace package is at `outputs/medx-bench-20261123/` beside the implementation checkout. Its `manifest.csv` maps every request to the input, source group and separate answer key. The packaged smoke batch includes eight verified radiographs.

The first OpenRouter run completed all 73 synthetic requests per candidate, with settings, predictions and scores in `outputs/medx-openrouter-20261123/` beside this checkout. Gemma 4 31B-it and Qwen3.8-27B matched 188/313 and 196/313 scored Thai facts, respectively. T1/T2 action agreement was 20/22 and 21/22. Both models frequently returned wrong numeric offsets for verbatim Thai quotes. Compute offsets from the verified transcript turn in a follow-up experiment.

The project owner approved the public NIH and bilingual cohorts for OpenRouter after Wan's direct ModelHarbor access ended (Nano, who arranged that access, still has it). The follow-up completed the remaining 74 requests per candidate, bringing both to 147/147. Strict five-finding CXR macro-F1 was 41.75% for Gemma and 46.24% for Qwen. Counting uncertain findings as positive gave 41.99% and 43.79%. Both scored 4/16 on the Thai biomedical reading probe. After reviewing this development baseline, the project owner selected Qwen for the next experiments. Independent Thai and CXR evaluation, retention and local LoRA serving remain open. Chest CT still requires paired data. [Benchmark plan](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0)

## Published fine-tuning benchmark · 23 November 2026

The [GitHub scorecard](https://github.com/Saltywan/MedX/blob/7b695dcbf0c4fd5ae840f5b0d483cecc474ac6a2/benchmarks/standard-v1/README.md) and [rebuild kit](https://github.com/Saltywan/MedX/blob/7b695dcbf0c4fd5ae840f5b0d483cecc474ac6a2/benchmarks/standard-v1-rebuild.zip?raw=true) are published at commit `7b695dc` in [PR #2](https://github.com/Saltywan/MedX/pull/2). The v1.1 baseline schedules 11,156 clinical items and 1,941 retention items per checkpoint. Clinical reasoning uses MedQA USMLE four-option (1,273), MedXpertQA Text (2,450) and MM (2,000). All 2,852 images used in MM were verified and decoded. WangchanThaiInstruct Medical and MEDIQA-SYNUR cover medical Thai and English nursing extraction. CheXpert has 518 frontal references from 500 patients, with five labels verified against Stanford consensus. CT-RATE access worked and the corrected manifest joins 3,002 volumes, 1,564 studies and 1,304 patients. One real CT volume passed a checksum and full decompression check. Full CT pixels total 468.19 GiB and CheXpert pixels still need staging. Retention covers Belebele Thai, paired Thai/English MGSM and IFEval. MATH-500 and ChartQA remain optional. Use local base, aligned-connector baseline for CT, and final checkpoint on identical inputs. See the dated run below for measured results and remaining panels. [Notion playbook](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0)

## Qwen3.8-27B zero-shot baseline · 24 November 2026

The ModelHarbor B200 run reported seven clinical benchmark scores before fine-tuning. The full table, actual splits, scorer differences and original scorecard are in the [run record](../../../outputs/medx-qwen-baseline-20261124/README.md). The aligned Primus pre-SFT baseline and reviewed product acceptance panels remain open. [Notion benchmark page](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0)

## OpenAI and LiveKit pilot · 23 November 2026

The synthetic OpenAI voice pilot exercised ASR, TTS, a Responses tool agent, Realtime 2.1 mini and GPT-Live 1.1. The cascade matched all four fields on 5/5 room attempts, Realtime on 3/5, and GPT-Live on 2/5. The native voice arms sometimes dropped the named allergen while preserving the denial. These are single-turn results from three scripts, including a repeated Thai case. See the [six-day lab plan](../../voice/experiments/openai_livekit/README.md) and the [pilot results](../../../outputs/medx-openai-livekit-20261123/README.md).

## Synthetic data pilot · 23 November 2026

GPT‑6.2 Sol completed 60 freshly authored fictional requests for an estimated $0.03 after Neon reviewed the data boundary. The strict scorer matched 14/24 Thai and 34/36 stage-grounding responses. All cited quotes or IDs were present. A manual readback found answer-format and minimum-quote issues. Keep the fixtures in development evaluation pending review. The original 73 synthetic requests stayed local and now have a blind review queue. Separately, 157 backend tests passed with isolated Postgres and S3, and a new regression reproduced HTTP 201 for stale pharmacy sign-off after a new allergy. Local Qwen comparison and a reviewed workflow fix remain open. [Pilot results](../../../outputs/medx-eval-pilot-20261123/README.md)

The 23 November staging-profile acceptance ran the real backend, worker and LiveKit with host Chrome, live Paxa speech and a deterministic local extraction fixture. Verified token release after claim, two-way UDP media, one saved `ClinicalText` and T1 compile per encounter, room cleanup, unclaimed-dispatch timeout, finalize replay, disconnect during extraction, and policy gates. A separate physical device and a human Thai listening review remain open. On the twelve OpenAI holdout scripts, exact facts were 12/12 typed, 11/12 cascade, 5/12 Realtime and 6/12 GPT-Live. [Acceptance evidence](../../../outputs/medx-livekit-acceptance-20261123/README.md)

## Updating this space

Date a material change and link its source or run artifact. Keep accepted decisions, proposed experiments and measured results distinguishable. If a decision changes, mark the previous choice as superseded in its design record and update the handoff. Keep this space to Markdown notes and links. Clinical records, credentials, image payloads and private model predictions belong in their approved storage.
