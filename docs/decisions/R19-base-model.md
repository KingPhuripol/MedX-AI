# R19 · Base model selection and zero-shot baseline plan

**Decision confirmed 23 November 2026.** Use **Qwen3.8-27B** as the MedX backbone for the next development experiments, including the shared LoRA pilot and the Primus CT connector. Retain Gemma 4 31B-it as the paired zero-shot reference and MedGemma 27B-it as the medical backup.

Both candidates completed all 147 development requests through OpenRouter. Qwen matched 196/313 Thai intake facts vs. 188/313 for Gemma and reached 46.24% five-finding frontal CXR macro-F1 vs. 41.75%. Counting uncertain findings as positive gives 43.79% vs. 41.99%. Qwen returned raw JSON on 67/73 synthetic requests vs. 0/73 for Gemma. After parsing, Gemma passed 33/33 Case Graph schemas vs. 32/33 for Qwen.

The working choice reflects the observed Thai and CXR leads. The Thai targets are synthetic and the NIH CXR labels are weak. Independent Thai and CXR evaluation, broader reasoning retention, local multimodal LoRA serving, and chest CT validation remain open. See the [benchmark plan and decision](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0) and the run report at `outputs/medx-openrouter-20261123/README.md` in the shared workspace.

The [published before-and-after scorecard](../../benchmarks/standard-v1/README.md) schedules 11,156 clinical items and 1,941 retention items per checkpoint. Start with MedQA USMLE, WangchanThaiInstruct Medical and MEDIQA-SYNUR. MedXpertQA Text/MM, CheXpert and CT-RATE cover harder clinical reasoning and image findings. MATH-500 and ChartQA are optional. Qwen inference on this suite and the reviewed Thai intake and Case Graph acceptance panels are pending.

## 1. Original shortlist · 12 November 2026

This section records the initial screening based on published evidence. Constraints come from `ReportProposal/docs/08`, `07`, `14` and `01`.

| Role | Model |
|---|---|
| **Provisional lead at screening** | **Gemma 4 31B-it** (dense, Apache 2.0) |
| **Backup** | **MedGemma 27B-it** (multimodal, Health AI Developer Foundations terms) |
| **Dev model** (laptop / free Colab) | **Gemma 4 E4B-it** (4-bit). Alternate for CXR wiring: MedGemma 1.5 4B-it |

The original plan called for a zero-shot comparison of the provisional lead, backup and Qwen3.8-27B. The completed development comparison covered Gemma and Qwen.

**Primary: Gemma 4 31B-it.** Released 31 Mar 2026 under Apache 2.0, so there is no flow-down clause to carry into our fine-tuned adapters. It takes text and images, handles structured JSON output and system prompts natively, and has a ~550M vision encoder. The card reports MedXpertQA-MM 61.3% for 31B, a hard medical image-text test. Google says it covers 140+ languages with 35+ out of the box. That is the best Thai prospect among the big candidates, but Thai is not named on the card (unverified for Thai clinical text). vLLM served it on day 0. LoRA support for Gemma 4 has a linked vLLM PR (#39291) whose merge status I could not confirm (unverified). It is close to the ~27B target in the proposal (30.7B). There is no medical-specific training and no published CXR/MIMIC score (unverified), which is why the backup stays alive.

**Backup: MedGemma 27B-it.** The only candidate with published medical-image results: MedQA 85.3 zero-shot, and a MIMIC-CXR report RadGraph F1 of 21.3 for the instruction-tuned version, with Google noting that fine-tuning on MIMIC improves it. Built on Gemma 3 with MedSigLIP, so it has the same serving path as Gemma. Fine-tuning and local use are allowed. The cost is the HAI terms: any derivative (our adapters, if distributed) must carry the use restrictions, a copy of the terms and notices, and Google can terminate. It is English-centred (the card says evaluation was mostly English). Thai-tuned MedGemma 27B variants from third parties exist (e.g. ThaiLLM-27B-Prescreen, Thai/English tags, no licence stated), which shows MedGemma can be pushed to Thai with SFT. Gemma 3 LoRA in vLLM has a linked PR (#32764, merge status unverified).

**Dev model: Gemma 4 E4B-it.** Same family, chat template and vLLM code path as the primary, Apache 2.0, small enough for a laptop (4-bit) or a free Colab T4. Use it to wire the Gateway, JSON schema, `cites`, abstention and LoRA hot-swap. Its quality does not matter. If the team wants a medical flavour for CXR wiring, MedGemma 1.5 4B-it (Jan 2026, Gemma 3 based, HAI terms) is the alternate. Do not read any accuracy result from the dev model as evidence for the 27-31B choice.

**Other candidates considered at screening.**
- **Qwen3.8-27B** (Aug 2026, Apache 2.0, native image+video, 262K context). Not the primary on paper, but a **required contender in the section 3 benchmark** (team decision, 2026-11-12). Strong general model, but its card lists no Thai or medical benchmark, and it uses a hybrid Gated DeltaNet architecture. Vision LoRA in vLLM is listed as complete for "Qwen VL series", but I found nothing confirming adapters on this specific hybrid model (unverified). It is the best Apache alternative if Gemma 4 LoRA serving turns out broken. It also had the lowest score in one Thai-to-SNOMED comparison (Qwen 3 generation, not 3.8).
- **Lingshu-32B** (MIT, Qwen2.5-VL based, Jun 2025). Still top-tier on medical VQA in an Apr 2026 benchmark, but it is a year old, about 33B, and I found no Lingshu successor. It stays a reference, not a base.
- **Typhoon.** No Typhoon vision-language chat model newer than Typhoon2-Vision (Qwen2-VL based, 2024). 2026 releases are Typhoon OCR (Qwen2.5-VL 3B/7B, then a 2B V1.5), Typhoon Translate 4B (Gemma 3) and Typhoon 2.1 Gemma (Gemma 3 12B). I found no Gemma 4 or Qwen3.5 based Typhoon (unverified, the SCB 10X Hugging Face page was not checked directly). Use Typhoon models only as Thai reference points or tool models (OCR, translation), not as the base.
- **Gemma 4 26B-A4B** (MoE, 25.2B total, 3.8B active; MedXpertQA-MM 58.1%). Faster at inference, but all weights still sit in memory, and MoE LoRA is less mature. Keep as a speed option.
- **HealthGPT-Pro-27B** (Qwen3.6 base, English/Chinese only) and Hulu-Med (self-reported wins over MedGemma on CXR report scoring): not Thai-capable or vendor-reported only. Ignored.

## 2. Comparison

GPU fit is my estimate from parameter count (BF16 = 2 bytes/param, 4-bit about 0.5 byte/param, plus KV cache and activations). It has not been measured. "Inf" = inference with vLLM. "Train" = LoRA training.

| Model | Size | Modalities | Thai | Medical | Licence | vLLM serve / LoRA | 24 GB | 48 GB | 80 GB |
|---|---|---|---|---|---|---|---|---|---|
| **Gemma 4 31B-it** [1][2] | 30.7B dense | Text, image, video | 140+ languages claimed; Thai not named (unverified) | MedXpertQA-MM 61.3; no CXR number | Apache 2.0 | Serve: yes (day 0) [3]. LoRA: PR #39291 listed [4], merge unverified | Inf: 4-bit only, tight. Train: no | Inf: FP8 OK. Train: QLoRA, short sequences | Inf: BF16 OK (~62 GB weights, small KV). Train: QLoRA OK; BF16 LoRA tight |
| **MedGemma 27B-it** [5][6] | 27B dense | Text, image (896 px, 256 tokens/image) | English-focused; no Thai claim | MedQA 85.3; CXR RadGraph F1 21.3 (zero-shot) | HAI terms (fine-tune OK, flow-down on derivatives) [7] | Serve: yes, documented [5]. LoRA: Gemma 3 PR #32764 [4], merge unverified | Inf: 4-bit only. Train: no | Inf: FP8 OK. Train: QLoRA | Inf: BF16 OK (~54 GB). Train: QLoRA OK; BF16 LoRA tight |
| **Qwen3.8-27B** [8][9] | 27B (28B in metadata) | Text, image, video | Not stated on card (unverified) | No medical scores on card | Apache 2.0 | Serve: yes [8]. Vision LoRA: Qwen VL listed done [4]; this model unverified. NeMo has a LoRA recipe [9] | Same as MedGemma 27B | Same | Same |
| **Gemma 4 26B-A4B** [2] | 25.2B total, 3.8B active | Text, image, video | As Gemma 4 | MedXpertQA-MM 58.1 | Apache 2.0 | Serve: yes [3]. LoRA: unverified | 4-bit weights ~14 GB, feasible for Inf | Inf OK | Inf OK (BF16 ~50 GB) |
| **Lingshu-32B** [10] | ~33B | Text, image | Not claimed (Qwen2.5-VL base) | Strong medical VQA (Jun 2025) | MIT | Qwen2.5-VL: serve and LoRA supported [4] | Inf: 4-bit, tight | Inf: FP8; QLoRA | Inf: BF16 tight (~66 GB) |
| **Gemma 4 E4B** (dev) [2][3] | ~4B effective | Text, image, audio, video | As Gemma 4 | n/a | Apache 2.0 | Serve: yes [3]. LoRA: unverified | Inf and LoRA OK | OK | OK |
| **MedGemma 1.5 4B** (dev alt) [11] | 4B | Text, 2D image, 3D via slices, WSI | English-focused | Medical-trained; 3D CT/MRI gains | HAI terms | Gemma 3 path | Inf and LoRA OK | OK | OK |
| **Typhoon OCR / Translate** [12] | 2B-7B / 4B | Image-to-text (OCR) / text | Thai-specialised | None | Check model cards (unverified) | Qwen2.5-VL / Gemma 3 paths | Fits | Fits | Fits |

The planned 8x B200 is a different league: 27-31B BF16 LoRA fits with room to spare. The table matters for the case where we get a smaller allocation.

Rule of thumb for planning: one 80 GB card is the minimum for BF16 serving of a 27-31B model. With 24 GB, use the 4B dev model for training and run 27-31B only as 4-bit inference. With 48 GB, QLoRA on the 27-31B model is realistic.

**Other fit facts**
- Strict JSON: vLLM guided decoding is model-agnostic, so it does not separate the candidates. Test it anyway on the chosen model.
- 3D CT later: MedGemma 1.5 4B handles 3D through up to 85 slices (~21,760 tokens) [11]. Our plan is a custom encoder feeding embeddings into the backbone. Whether vLLM accepts raw image embeddings for Gemma 4 or MedGemma is unverified (already an open point in doc 08).
- Contamination: MedGemma was trained on MIMIC-CXR (so use official test splits, per doc 01). Gemma 4 has no such disclosure (unverified).

## 3. Original zero-shot baseline plan and held-out evaluation

Purpose: the "Base Model before fine-tuning" row of Table 3.2 in `14-evaluation.md`, and the primary vs backup decision. Same prompts, same decoding (greedy), same vLLM version for every model. No fine-tuning.

**Models to run (all required):** Gemma 4 31B-it, MedGemma 27B-it and Qwen3.8-27B. Add Gemma 4 E4B as the floor.

**Tasks and metrics (from doc 14):**
- CXR finding classification on the MIMIC-CXR official test split, labels extracted from reports (never feed the study's own report): Macro-F1 and AUROC (needs a score per finding, so ask for a probability field or use token logprobs), 95% patient-level bootstrap CI.
- CXR report generation on the same split: F1-RadGraph (radgraph-xl, complete F1 primary), ROUGE-L secondary; blinded expert error review on a small sample if experts are available.
- Text-only clinical tasks on MIMIC-IV notes, vitals and labs as text: care-suggestion accuracy against tests ordered after the assessment time; department suggestion against the `services` proxy label (ED patients who were admitted).
- Abstention: coverage and accuracy on answered cases, using the rule-based abstention in DESIGN.md C2. Also check the model abstains when a data type is missing.
- Thai: Thai patient conversation set built from synthetic scripts (not MIMIC): key-data extraction accuracy and department suggestion. Also a parallel English version of the same cases, so the Thai-English gap is measured.
- Contract compliance (not in Table 3.2, but it decides whether the model can be a Provider): JSON schema validity rate with and without guided decoding; share of `cites` that are inside the node's actual inputs (the Executor check in DESIGN.md C6); `read_types` honesty.
- Serving: vLLM throughput and latency per case, peak memory, and a LoRA smoke test (load two adapters, swap per request, with an image in the request).
- CT/MRI: out of scope for this baseline. CT-RATE and CT-CHAT comparison comes with the 3D encoder.

**Decision rule (proposal, to be agreed):** keep Gemma 4 31B unless another candidate is better on CXR Macro-F1, RadGraph F1 or the Thai set with non-overlapping 95% CIs, or Gemma 4 fails the LoRA smoke test and the other passes. Between Gemma 4 31B and Qwen3.8-27B (both Apache 2.0), a clear Thai win counts as much as a CXR win, since Thai is the bigger unknown. If results are close, prefer the Apache model.

### Evaluation protocol update, 23 November 2026

For the first backbone comparison, select on development patients. Reserve the official MIMIC-CXR test patients for a final comparison of the selected checkpoint and prespecified baselines.

- Use one matched frontal view and a multi-label prompt. The primary CXR endpoint is positive-class macro-F1 for atelectasis, cardiomegaly, consolidation, edema and pleural effusion. Report per-finding scores and eligible patient counts. Score report generation separately as a secondary endpoint when paired references are verified. This follows the finding comparison in [NV-Reason-CXR, section 4.2](https://arxiv.org/html/2510.23968v1).
- Prioritize grounded Thai intake in a close Thai-versus-CXR trade-off among candidates that meet the serving, retention and minimum imaging criteria. Use paired patient-level differences on development, inspect errors and expand the sample if the comparison is inconclusive. Agree on numerical margins before examining candidate scores.

The [working benchmark and dataset plan](https://app.notion.com/p/4208befbcb22811b9935e196f85f13d0) records proposed cohort sizes and training mixtures.

## 4. Risks and open points

- **vLLM LoRA on the vision model is unconfirmed for Gemma 4 and Gemma 3.** The tracking issue lists PRs but I could not see that they merged. Test first on the dev model; fall back to merging adapters into the weights (loses hot-swap) or to Qwen3.8 / Qwen2.5-VL-based Lingshu.
- **Primary has no published CXR/MIMIC number and no named Thai support.** Its pick rests on a general medical benchmark and licence. The bake-off in section 3 can overturn it.
- **HAI terms (backup) add obligations on derivatives** and allow termination. Check with the advisor before any adapter is shared outside the team. The terms do not explicitly mention commercial use.
- **Benchmark evidence is vendor-reported and thin for Thai.** The only head-to-head Thai clinical comparison I found (Thai records to SNOMED CT) is a different task and older models. Treat Thai as unknown until our own test.
- **Memory numbers are estimates**, and the custom 3D encoder path in vLLM is still unconfirmed. Both need a real measurement in the first GPU week.

## Sources

1. Gemma releases: https://ai.google.dev/gemma/docs/releases
2. Gemma 4 26B-A4B card (31B figures included): https://huggingface.co/google/gemma-4-26B-A4B
3. vLLM Gemma 4 launch post: https://vllm.ai/blog/gemma4
4. vLLM multimodal LoRA tracking issue: https://github.com/vllm-project/vllm/issues/31479 and LoRA docs https://docs.vllm.ai/en/latest/features/lora.html
5. MedGemma 27B-it card: https://huggingface.co/google/medgemma-27b-it
6. MedGemma technical report: https://arxiv.org/abs/2507.05201
7. HAI-DEF terms: https://developers.google.com/health-ai-developer-foundations/terms
8. Qwen3.8-27B card: https://huggingface.co/Qwen/Qwen3.8-27B
9. NVIDIA NeMo Qwen3.8-27B LoRA recipe: https://docs.nvidia.com/nemo/automodel/recipes-e2e-examples/qwen3-8-27b
10. Lingshu report: https://arxiv.org/abs/2506.07044
11. MedGemma 1.5 model card: https://developers.google.com/health-ai-developer-foundations/medgemma/model-card
12. Typhoon OCR: https://arxiv.org/abs/2601.14722 ; Typhoon on Gemma 3: https://deepmind.google/models/gemma/gemmaverse/typhoon/
13. ThaiLLM-27B-Prescreen (MedGemma-based Thai prescreen model): https://huggingface-proxy.pages.dev/ThaiLLM/ThaiLLM-27B-Prescreen
