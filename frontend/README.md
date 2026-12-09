# MedX staff workspace

The staff app uses Next.js and the generated MedX OpenAPI types. Sign-in, work, clinical evidence, visit history, and the Case Graph use the same-origin API proxy. The server keeps the bearer token in an HTTP-only cookie. The interface supports Thai and English, and clinical source text retains its recorded language. History includes managed visits and read-only earlier records with their saved graph and Snapshot. Clinical staff can add an allergy assessment or a full home-medication review. They use the latest assessment as a save precondition. Pharmacy continues to sign the current screened order and frozen Snapshot. Nurses can record supplemental oxygen and ACVPU consciousness with the vital signs, and the case shows the Red-flag Node's NEWS2 score with its parts. When values are missing the score is a lower bound, so a low total reads "Not enough data" and higher bands read "At least …". "Record new vital signs" saves a new Vitals item; earlier readings stay in the Snapshot and the Red-flag rules still check them, because Vitals has no correction field. Doctors record the visit diagnosis (free text, optional ICD-10, one primary); the system never suggests one. The pharmacist page follows the Figma "Case -- Pharmacist" frame. A 3-step strip shows Check the prescription, Review screening and sign, and Call the patient and hand over. Step 2 is the same pharmacist's sign-off, because a second dispensing pharmacist is out of scope. Step 3 is the dispense work that appears once the review is signed. The "Dispense and hand over" section shows a six-item double-check list (the `DispenseCheck` enum in the contract, with its wording in `components/pharmacy/dispense.tsx`). Staff tick every item, then "Call the patient" (use "Call again" after no answer) and "Hand over", which records whether the patient or a named relative took the medicine, with an optional note. The server refuses a dispense when the review is unsigned, the prescription changed after signing, or new evidence started a newer review. The case then reads "Dispensed / completed", the work leaves the queue, and the case history lists the calls and the handover with the signed order IDs and Snapshot hash. Ticks are kept in the browser until handover; a reload clears them. Each medicine is a card with Mark checked and Problem; a problem opens inline with a type and details. "Return to doctor for revision" sends one hold whose reason lists every flagged line, after a confirm. "Review screening results" stays disabled until every line is checked and none is flagged. The side column shows the system assessment, the intake chief complaint and the doctor's diagnosis, and an activity history lists saves, holds, revisions and reviews. The screening summary puts every allergy rule on the allergy line, so undocumented allergy history shows as a warning, not a tick. A drug-class match (for example amoxicillin against a penicillin allergy, from TMT or free text) counts as a possible allergy conflict. FEST relevance levels are Norwegian in the source; the app shows English or Thai and keeps the original as a tooltip (FEST consequence text stays Norwegian). On the Case Graph page the vitals and labs Readers are named separately. Known gap: when a newer graph replaces an older one, the older checkpoint stays "Awaiting confirmation"; the case page lists it under earlier assessments. The case header names the current stage (for example "Pharmacist reviewing") instead of showing the patient ID; a prescription returned for revision shows "Prescription returned to doctor", even though the pharmacy review is still open as blocked. Editing a department suggestion uses the same department list as the manual referral. The recorded care review names the data it used by graph node ("Based on · Lab results, Vital signs") instead of output IDs.

Open a case from anywhere in its queue row. Saved intake information has a read view and an explicit Edit action. Nurses can choose a department during intake, even before a T1 suggestion is available. The handoff shows the department and nurse on the doctor’s case page.

## Development

Run PostgreSQL, SeaweedFS, and the MedX backend using the repository setup. Apply the backend migrations and start the Case Graph runtime. Then run the frontend with Node.js 22 or later.

```sh
cd frontend
npm ci
MEDX_BACKEND_URL=http://127.0.0.1:8000 npm run dev
```

Enable `MEDX_UI_LIVE_VOICE=1` on the frontend server after configuring the backend LiveKit URL and dispatch, the intake worker, and the local speech dependencies or approved service. The default leaves manual intake available without creating a voice session. The staff page reads voice status without minting tokens and requests a token when staff join. The optional voice dialogue uses Thai in either interface language.

Use `npm run generate` after changing `schemas/openapi.json`. `npm run check` runs TypeScript and ESLint. A production check is `npm run build`.

## Browser tests

Use a disposable local PostgreSQL database and S3 endpoint. The synthetic harness uses the real API, storage, job queue, and runtime, with a deterministic model port and fictional pharmacy reference data. It seeds synthetic staff accounts with the test-only password in `tests/synthetic_backend.py`. The harness accepts only loopback database and storage endpoints.

In one terminal, with the disposable `MEDX_DATABASE_URL` and `MEDX_S3_ENDPOINT_URL` exported:

```sh
cd backend
uv sync --locked
uv run alembic upgrade head
PYTHONPATH="$PWD" MEDX_RUNTIME_ENABLED=false uv run uvicorn synthetic_backend:app \
  --app-dir ../frontend/tests --host 127.0.0.1 --port 8015
```

In a second terminal:

```sh
cd frontend
npm run build
MEDX_BACKEND_URL=http://127.0.0.1:8015 npm run start -- --hostname 127.0.0.1 --port 3015
```

In a third terminal, from `frontend/`:

```sh
npx playwright install chromium
npm run test:e2e
```

The test suite exercises staff workflow through HTTP, reloads saved state, and checks the header and main content order on desktop and mobile. Run `npx playwright install webkit` and `MEDX_UI_TEST_BROWSER=webkit npm run test:e2e` to verify the same build in WebKit. A deployed LiveKit worker and microphone permission are required for live voice testing.
