# Figma frames and where they are in the app

Checked 9 Dec 2026 against the "Ui" page of the Figma file "Senoir" (view-only access, so the Dev Mode annotations, the green numbered markers, were not readable).

✅ built · 🟡 built, but it looks or works differently · ❌ not built

## Nurse

| Figma frame | In the app |
|---|---|
| Home -- Nurse | ✅ Worklist (`/worklist`) |
| Case -- Nurse | ✅ Case page, "งานในเคส" tab |
| Recording -- Nurse | ✅ Voice intake on the case page (only when voice is turned on) |
| Save draft Successfully -- Nurse | 🟡 No single draft button. Each section (chief complaint, vital signs) saves by itself |
| Recommend Sent, Confirm sent, Sent Case, Sent Successfully -- Nurse | 🟡 "ส่งต่อแผนก" section: confirm or edit the AI department suggestion, then "Record intake decision". Inline form, not a popup |
| Recommend Sent Select Other, Confirm sent Other Dept -- Nurse | ✅ "เลือกแผนก" dialog |
| Urgent Sent, Urgent Sent Successfully -- Nurse | ✅ "ส่งต่อแพทย์ทันที" in the referral panel: confirm popup, then an emergency-department handoff marked urgent |
| Screening History, Inside Screening History -- Nurse | ✅ "ประวัติการคัดกรอง" (`/history`) |
| Case Graph -- Nurse | ✅ "Case Graph" tab on the case page (shows once the case has a graph) |

## Doctor

| Figma frame | In the app |
|---|---|
| Home -- Doctor | ✅ Worklist |
| Case -- Doctor2 | ✅ Case page |
| Case Open Original Patient Statement -- Doctor2 | ✅ "คำบอกเล่าของผู้ป่วย" on the case page |
| Change Case Diagnosis -- Doctor2 | ✅ Diagnosis section |
| Comfirm Sent Case, Sent Case Successfully -- Doctor2 | 🟡 "Save prescription" sends it to pharmacy. No confirm popup |
| Return Medicine, Confirm Sent Return Medicine, After Confirm Sent Return Medicine -- Doctor2 | ✅ "เภสัชกรส่งใบสั่งยากลับ" and "แก้ไขใบสั่งยาที่ส่งกลับ" |
| Screening History, Inside Screening History -- Doctor | ✅ Visit history |
| Case Graph -- Doctor | 🟡 "Case Graph" tab: node counts, connections, node details, Snapshot, Export JSON. No colour legend or Replay panel like the frame |

## Pharmacist

| Figma frame | In the app |
|---|---|
| Home, In Home -- Pharmacist | ✅ Worklist |
| Case, Verify Case -- Pharmacist | ✅ Pharmacist page (3-step strip, follows "Case -- Pharmacist") |
| Return Case -- Pharmacist1 | ✅ "Return to doctor for revision" |
| Sent Case, Sent Case Successfully -- Pharmacist1 | ✅ Sign the review |
| Every "-- Pharmacist2" frame (Receive Case, Pass, Not Pass, Not Pass Return, Receive Return Case …) and Sent Return Case Back to Pharmacist2 | ❌ A second pharmacist's double-check is out of scope. The same pharmacist does the dispense check (step 3) |
| Case Graph -- Pharmacist | ✅ "Case Graph" tab |

## Patient

| Figma frame | In the app |
|---|---|
| Home, Voice Agent, Confirm Voice Agent, Agent Case, Arrival Confirmed -- User | ❌ No patient screens. The Voice Agent runs as a LiveKit worker (`voice/`) with no patient UI |
| Wait for Nurse / Doctor / Medicine, Your Turn (Nurse / Doctor / Medicine) -- User | ❌ No queue screen for patients |

## Components

| Figma component | In the app |
|---|---|
| Nurse Toast, Doctor Toast | 🟡 Short status text under the button ("Vital signs saved.") |
| Input-check alert (designer's note: use the "Urgent Sent -- Nurse" popup) | ✅ `frontend/src/components/form-check.tsx`. One popup lists every field that is missing or out of range |
