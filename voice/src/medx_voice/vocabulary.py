"""The closed list of English terms the ASR correction step may write (correction.py).

Generic (INN) names of medicines common in Thai outpatient care, written by the team; not copied from the TMT,
whose licence for redistribution is still a team decision. Each term may carry Thai-script spellings: a
Thai-script span the ASR heard can only be corrected to a term through one of them (correction.py compares
like with like). `terms.TERMS` is included as well, so every term the fixed map knows is also a candidate.

Add a medicine or a spelling when role-play finds one the ASR keeps getting wrong. Keep each English form
exact: it is what the nurse and the TMT picker see.
"""

from __future__ import annotations

from .terms import TERMS

DRUGS: dict[str, tuple[str, ...]] = {
    # Pain, fever, inflammation
    "naproxen": ("นาพรอกเซน", "นาโปรเซน"),
    "diclofenac": ("ไดโคลฟีแนค", "ไดโคลฟีแนก"),
    "celecoxib": ("เซเลคอกซิบ",),
    "etoricoxib": ("อีโทริคอกซิบ",),
    "tramadol": ("ทรามาดอล",),
    "morphine": ("มอร์ฟีน",),
    "codeine": ("โคเดอีน",),
    "colchicine": ("คอลชิซีน",),
    "allopurinol": ("อัลโลพูรินอล", "อัลโลพูรีนอล"),
    "prednisolone": ("เพรดนิโซโลน",),
    "dexamethasone": ("เดกซาเมทาโซน",),
    "NSAIDs": ("เอ็นเสด", "เอ็นเซด"),
    # Heart and blood
    "clopidogrel": ("โคลพิโดเกรล",),
    "warfarin": ("วาร์ฟาริน", "วาฟาริน"),
    "rivaroxaban": ("ริวาร็อกซาบาน",),
    "apixaban": ("อะพิซาบาน",),
    "nifedipine": ("นิเฟดิปีน", "นิเฟดิพีน"),
    "enalapril": ("อีนาลาพริล", "เอนาลาพริล"),
    "lisinopril": ("ลิซิโนพริล", "ไลซิโนพริล"),
    "atenolol": ("อะทีโนลอล", "อะทิโนลอล"),
    "metoprolol": ("เมโทโพรลอล",),
    "propranolol": ("โพรพราโนลอล",),
    "carvedilol": ("คาร์เวดิลอล",),
    "bisoprolol": ("บิโซโพรลอล",),
    "hydrochlorothiazide": ("ไฮโดรคลอโรไทอะไซด์",),
    "furosemide": ("ฟูโรซีไมด์", "ฟูโรเซไมด์"),
    "spironolactone": ("สไปโรโนแลกโทน",),
    "isosorbide dinitrate": ("ไอโซซอร์ไบด์",),
    "atorvastatin": ("อะทอร์วาสแตติน", "อะโทวาสแตติน"),
    "rosuvastatin": ("โรสุวาสแตติน",),
    "gemfibrozil": ("เจมไฟโบรซิล",),
    "fenofibrate": ("ฟีโนไฟเบรต",),
    # Diabetes and thyroid
    "glipizide": ("กลิพิไซด์",),
    "gliclazide": ("กลิคลาไซด์",),
    "glibenclamide": ("ไกลเบนคลาไมด์", "กลิเบนคลาไมด์"),
    "pioglitazone": ("ไพโอกลิตาโซน",),
    "sitagliptin": ("ซิตากลิปติน",),
    "empagliflozin": ("เอมพากลิโฟลซิน",),
    "dapagliflozin": ("ดาปากลิโฟลซิน",),
    "levothyroxine": ("เลโวไทรอกซีน",),
    "methimazole": ("เมทิมาโซล",),
    # Stomach
    "pantoprazole": ("แพนโทพราโซล",),
    "famotidine": ("ฟาโมทิดีน",),
    "domperidone": ("ดอมเพอริโดน",),
    "metoclopramide": ("เมโทโคลพราไมด์",),
    "loperamide": ("โลเพอราไมด์",),
    # Infection
    "amoxicillin-clavulanate": ("อะม็อกซี่คลาฟ",),
    "dicloxacillin": ("ไดคล็อกซาซิลลิน",),
    "cephalexin": ("เซฟาเลกซิน", "เซฟาเล็กซิน"),
    "ceftriaxone": ("เซฟไตรอะโซน",),
    "azithromycin": ("อะซิโทรมัยซิน", "อะซิโธรมัยซิน"),
    "clarithromycin": ("คลาริโทรมัยซิน",),
    "roxithromycin": ("ร็อกซิโทรมัยซิน",),
    "doxycycline": ("ด็อกซีไซคลิน", "ดอกซีไซคลิน"),
    "ciprofloxacin": ("ซิโปรฟลอกซาซิน",),
    "levofloxacin": ("ลีโวฟลอกซาซิน",),
    "norfloxacin": ("นอร์ฟลอกซาซิน",),
    "metronidazole": ("เมโทรนิดาโซล",),
    "co-trimoxazole": ("โคไตรม็อกซาโซล", "โคไตรมอกซาโซล"),
    "sulfa": ("ซัลฟา",),
    "nitrofurantoin": ("ไนโตรฟูแรนโทอิน",),
    "fluconazole": ("ฟลูโคนาโซล",),
    "acyclovir": ("อะไซโคลเวียร์",),
    "oseltamivir": ("โอเซลทามิเวียร์",),
    # Allergy and airways
    "cetirizine": ("เซทิริซีน",),
    "loratadine": ("ลอราทาดีน",),
    "chlorpheniramine": ("คลอเฟนิรามีน",),
    "salbutamol": ("ซัลบูทามอล",),
    "montelukast": ("มอนเทลูคาสท์",),
    "budesonide": ("บูเดโซไนด์",),
    "theophylline": ("ธีโอฟิลลีน",),
    # Nerves and mood
    "gabapentin": ("กาบาเพนติน",),
    "pregabalin": ("พรีกาบาลิน",),
    "amitriptyline": ("อะมิทริปไทลีน",),
    "sertraline": ("เซอร์ทราลีน",),
    "fluoxetine": ("ฟลูออกซีทีน",),
    "lorazepam": ("ลอราซีแพม",),
    "diazepam": ("ไดอะซีแพม",),
    "alprazolam": ("อัลปราโซแลม",),
    "clonazepam": ("โคลนาซีแพม",),
    "carbamazepine": ("คาร์บามาซีพีน",),
    "phenytoin": ("ฟีนิโทอิน",),
    "valproate": ("วาลโปรเอต",),
    "levetiracetam": ("ลีวีไทราซีแทม",),
    # Other
    "tamsulosin": ("แทมซูโลซิน",),
    "finasteride": ("ฟีนาสเตอไรด์",),
    "sildenafil": ("ซิลเดนาฟิล",),
    "folic acid": ("โฟลิก",),
    "ferrous sulfate": ("เฟอรัส",),
}

VOCABULARY: dict[str, tuple[str, ...]] = {**{k: tuple(v) for k, v in TERMS.items()}, **DRUGS}
"""English term -> its Thai-script spellings (possibly none). The terms the correction step may write."""
