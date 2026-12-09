# MedX manual QA checklist

Site: https://medx.areazeroai.com (frontend on Vercel, backend and MedGemma 2 E4B on B200)
Tested: 9 Dec 2026 with synthetic patients only. Result column: ✅ pass, ⚠️ works with an issue, ❌ fail, ⏭️ not tested.

Accounts: `nurse-demo`, `doctor-demo`, `pharmacist-demo`, `admin-demo`. All use the same password, `MEDX_DEMO_PASSWORD` in `/root/nano-b200/medx-deploy/secrets.env` on B200. Never put real patient data into this site.

## Before you start

| # | Check | How | Expected | Result |
|---|---|---|---|---|
| 0.1 | Site is up | Open the link | Login page "เข้าสู่ระบบบุคลากร" in under 2 s | ✅ (0.4 s) |
| 0.2 | Backend is reachable | Log in | Worklist loads, no "network error" | ✅ |
| 0.3 | AI is on | Worklist, start a case | AI suggestion appears (not "rules only") | ✅ runtime `models`, Provider `medgemma-2-e4b` |
| 0.4 | After a B200 restart | `ssh b200 'bash /root/nano-b200/medx-deploy/up.sh && bash /root/nano-b200/medx-deploy/model.sh'` | Site works again | ⚠️ manual step, no auto-restart |

## 1. Login and session

| # | Check | Expected | Result |
|---|---|---|---|
| 1.1 | Wrong password | Thai error message, stays on login | ✅ |
| 1.2 | Each role logs in | Nurse, doctor and pharmacist each see their own worklist title and sidebar | ✅ |
| 1.3 | Deep link while logged out | Redirects to `/login?next=…`, returns to the same page after login | ✅ |
| 1.4 | Sign out | Back to login; Back button doesn't show data | ✅ |
| 1.5 | Thai / EN toggle | Every label switches | ✅ |

## 2. Nurse (`nurse-demo`)

| # | Check | Expected | Result |
|---|---|---|---|
| 2.1 | Worklist | Counts (critical, waiting, ready), search, filters, red-flag cases highlighted | ✅ |
| 2.2 | Live updates | "Live updates" indicator turns on | ✅ |
| 2.3 | New case + vitals | NEWS2 total and per-parameter score shown | ✅ |
| 2.4 | Chief complaint in Thai (e.g. "ปวดศีรษะรุนแรงทันที แขนขวาอ่อนแรง พูดไม่ชัด") | Red flag "critical" for stroke | ⚠️ works, but the alert text is English in the Thai UI |
| 2.5 | AI department suggestion | Suggests emergency in about 10 s with a rationale | ⚠️ works, rationale and summary come back in English |
| 2.6 | Human Checkpoint | Confirm / reject / edit each AI output; status moves to "แพทย์กำลังตรวจ" | ✅ |
| 2.7 | Allergy history | Add Amoxicillin, reaction, severity; chip shows on the case | ✅ |
| 2.8 | Home medicines | TMT search ("warfarin") finds the product with TPU code; status "ใช้อยู่"; review saves | ✅ |
| 2.9 | Voice panel | Says voice is off and offers typing instead; nothing breaks | ✅ (voice is off on purpose) |

## 3. Doctor (`doctor-demo`)

| # | Check | Expected | Result |
|---|---|---|---|
| 3.1 | Open the case | Red flag, NEWS2, allergies, home medicines and nurse handoff summary visible | ✅ |
| 3.2 | New prescription | TMT search for aspirin and amoxicillin, dose / unit / route / frequency | ✅ |
| 3.3 | Optional draft screening | Shows pair results before saving | ✅ |
| 3.4 | Save prescription | "Prescription saved, awaiting pharmacy review"; case leaves doctor queue | ✅ |
| 3.5 | Diagnosis | Can be recorded; prescribing doesn't require it | ⚠️ pharmacist sees "No diagnosis recorded" |
| 3.6 | Clinical note, lab, CXR tabs | Forms open | ⏭️ CXR upload not tested in UI |

## 4. Pharmacist (`pharmacist-demo`)

| # | Check | Expected | Result |
|---|---|---|---|
| 4.1 | Allergy conflict | Amoxicillin prescribed vs Amoxicillin allergy flagged | ✅ |
| 4.2 | Drug interaction | Aspirin + warfarin flagged ("Should be avoided") | ⚠️ found, but the FEST text is in Norwegian |
| 4.3 | Coverage | Pairs not fully checked are shown as such, not hidden | ✅ (3 pairs partial: DDInter doesn't match salt names like "warfarin sodium") |
| 4.4 | Step 1: check each medicine | "Review screening results" stays disabled until all are checked | ✅ |
| 4.5 | Step 2: sign the review | Confirm/reject each output, optional comment, "Pharmacy review recorded" | ✅ |
| 4.6 | Step 3: dispense | Call patient works before ticking; "Hand over" stays disabled until all 6 checks are ticked | ✅ |
| 4.7 | Finish | Status "Dispensed / completed", all 3 steps green | ✅ |

## 5. Cross-cutting

| # | Check | Expected | Result |
|---|---|---|---|
| 5.1 | Case Graph tab | Nodes, runs, Provider, checkpoint, JSON export | ✅ (4 nodes, 0 failed, Provider medgemma-2-e4b) |
| 5.2 | Visit history, clinical evidence | Pages open with the saved items | ✅ |
| 5.3 | Phone (375 px) | No sideways scroll, buttons reachable | ✅ |
| 5.4 | Form labels | Every field has a label | ✅ |
| 5.5 | Security headers | CSP, X-Frame-Options, nosniff, Referrer-Policy | ❌ only HSTS |
| 5.6 | favicon, robots.txt | Present; site not indexed | ❌ both 404, no noindex |

## 6. Backend, AI and Gateway (API run on staging, 9 Dec 2026)

| # | Check | Result |
|---|---|---|
| 6.1 | Login per role, bad / tampered / `alg=none` tokens, lockout after 5 tries | ✅ |
| 6.2 | `/docs` and `/openapi.json` hidden in staging; CORS only for medx.areazeroai.com | ✅ |
| 6.3 | Role matrix matches `permissions.py` (wrong reviewer, wrong role, service-only routes) | ✅ |
| 6.4 | Full flow by API, idempotency, out-of-order steps give clear error codes | ✅ |
| 6.5 | Red flag can't be cleared by rejecting outputs; prompt injection ignored | ✅ |
| 6.6 | Gateway log: every call has Provider `medgemma-2-e4b`, pinned revision, `local_only`, prompt/response hashes only | ✅ |
| 6.7 | `local_only` refused for any URL off the allowlist (tricks like `127.0.0.1:8003.evil.com`, `@evil`, `localhost`, `[::1]`) | ✅ |
| 6.8 | Regenerate: identical Provider fully cached; removing Red-flag or the checkpoint refused | ✅ |
| 6.9 | Live events (SSE) stream, filter and replay | ✅ |
| 6.10 | Concurrent writes (5 at once) keep one winner, no duplicates | ✅ |
| 6.11 | AI timing: model call about 2 s; complaint to nurse checkpoint about 5 s | ✅ |

## Fixed on 9 Dec 2026

| Issue | Fix |
|---|---|
| AI suggested departments that don't exist (general_medicine, orthopedics…) | Gateway restricts the answer to the 6 referral departments; confirming an invalid one is refused |
| Doctor not warned when prescribing a drug the patient is allergic to | Draft is checked with the Pharma allergy rules (including drug classes); the doctor must tick an acknowledgement to save |
| CXR image never read | CXR Reader uses MedGemma when no specialist CXR Provider exists |
| No alert for "worst headache of my life" / stiff neck | Red-flag rule set `synthetic-0.6` adds a thunderclap headache rule (0.5 kept for Replay) |
| Staff could edit the Alerts output to empty | Edit on Alerts refused; confirm and reject still work |
| Very long, empty or NUL text, long patient names gave 500 or broke the encounter | Contract 1.15.0 limits; 422 instead |
| DDInter missed salt names ("warfarin sodium") | Retries with the salt word stripped when it maps to one drug |
| FEST text in Norwegian | Folded behind "Original FEST note (Norwegian)" under the translated severity |
| Red-flag text English in Thai mode | Thai text for symptom and coverage alerts |
| Missing security headers, favicon, robots | CSP, X-Frame-Options, nosniff, Referrer-Policy, Permissions-Policy; MedX logo; robots.txt and noindex |
| `already_dispensed` never returned; duplicate checklist items accepted | Both fixed |
| vLLM listened on all interfaces with its key in `ps` | Binds 127.0.0.1; key passed by environment |

## Issues, most important first

1. **No security headers** besides HSTS. Add CSP, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and `Referrer-Policy` in `frontend/next.config.ts`.
2. **AI output language.** Rationale and case summary come back in English for a Thai complaint and Thai UI. The prompt should ask for the UI language.
3. **FEST interaction text is Norwegian.** Show the English/Thai severity and a short translated note, or hide the raw Norwegian text.
4. **Red-flag alert text is English** ("Synthetic rule: confirm with the patient") in Thai mode.
5. **DDInter misses salt names** ("warfarin sodium"), so some pairs show partial coverage.
6. **Durability.** Quick tunnel URL changes when the pod restarts; there is no auto-restart, so rerun `up.sh` and `model.sh`. Voice is off.
7. **Small polish.** favicon and robots.txt missing; login page has no project context; the referral list has 6 departments.

## Still open

- AI over-triages to emergency (ankle sprain, mild fever). Needs prompt work or the LoRA (Wan, Nano).
- Adult NEWS2 and vital thresholds are applied to children.
- Lockout counts per username and IP; behind the Vercel proxy every user shares one IP.
- An uploaded "image" is checked by content type only.
- Quick tunnel URL changes when the B200 pod restarts; no auto-restart. Voice is off.
- Gateway prompt version was not bumped (`gw-2`), so a cached T1 answer from before the department fix can be reused for an identical Snapshot.
- Evaluation gold labels were made with `synthetic-0.5`; cases with a stiff neck may now show an extra alert.
