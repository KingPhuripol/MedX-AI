"""Thai-script English terms back to English (R32 section 4: code-switching).

Typhoon ASR Realtime is tuned for Thai-dominant speech and writes English words in Thai script, so
"CT" may come out as ซีที and "paracetamol" as พาราเซตามอล. Staff and the Reader: Text expect the
English term, so the worker maps a small list back before extraction and before saving the transcript.
The ASR's original text is kept next to the normalised text in the saved transcript (`[ASR: ...]`), so a
substitution can always be checked against what was heard.

Thai has no spaces between words, so matching is by substring. Longer spellings are tried first, and
only spellings that are not part of common Thai words are listed (e.g. bare "พารา" is left alone).
Add terms here as the synthetic role-play scripts find them; keep each spelling's English form exact.
"""

from __future__ import annotations

import re

TERMS: dict[str, tuple[str, ...]] = {
    # Imaging and tests
    "CT": ("ซีทีสแกน", "ซี ที สแกน", "ซีที", "ซี ที"),
    "X-ray": ("เอ็กซ์เรย์", "เอ็กซเรย์", "เอกซเรย์", "เอกซ์เรย์", "เอ็กเรย์", "เอ็กซ์-เรย์"),
    "MRI": ("เอ็มอาร์ไอ", "เอ็ม อาร์ ไอ", "เอ็มอาไอ"),
    "ECG": ("อีซีจี", "อี ซี จี", "อีเคจี", "อี เค จี"),
    "ultrasound": ("อัลตราซาวด์", "อัลตร้าซาวด์", "อัลตราซาวนด์", "อุลตร้าซาวด์"),
    "CBC": ("ซีบีซี", "ซี บี ซี"),
    "ICU": ("ไอซียู", "ไอ ซี ยู"),
    "COVID-19": ("โควิด-19", "โควิด 19", "โควิด"),
    # Drugs often said in English. Some spellings are ASR misspellings seen in the 7 Dec 2026 POC (Typhoon,
    # Pathumma, Typhoon Whisper on synthetic clips), e.g. "เพนิซินลิน", "แอมโลดิพิน", "เม็ดฟอร์มิน".
    "paracetamol": ("พาราเซตามอล", "พาราเซตตามอล", "พาราเซตามอน", "พาราเซตามโอน", "ยาพารา"),
    "ibuprofen": ("ไอบูโพรเฟน", "ไอบูโปรเฟน", "ไอบูโพรเฟ่น", "ไอบูโพลเฟน", "ไอบูโพราเฟน"),
    "amoxicillin-clavulanate": ("อะม็อกซี่คลาฟ",),  # longer, so it wins over "อะม็อกซี่" below
    "amoxicillin": ("อะม็อกซีซิลลิน", "อะมอกซีซิลลิน", "อะม็อกซีซิลิน", "อะม็อกซี่"),
    "penicillin": ("เพนิซิลลิน", "เพนนิซิลลิน", "เพนิซิลิน", "เพนิซินลิน", "เพณิซินลิน"),
    "aspirin": ("แอสไพริน", "แอสไพรีน", "แอสปิริน"),
    "metformin": ("เมตฟอร์มิน", "เม็ทฟอร์มิน", "เม็ดฟอร์มิน", "เมตรฟอร์มิน"),
    "insulin": ("อินซูลิน",),
    "omeprazole": ("โอเมพราโซล",),
    "amlodipine": ("แอมโลดิปีน", "แอมโลดิพีน", "แอมโลดิพิน"),
    "losartan": ("โลซาร์แทน", "โลซาแทน"),
    "simvastatin": ("ซิมวาสแตติน", "ซิมวาสตาติน"),
}

# "ยาพารา" keeps the Thai word for medicine in front: "ยา paracetamol".
_PREFIX_KEEP: dict[str, str] = {"ยาพารา": "ยา "}

_SPELLINGS: list[tuple[str, str]] = sorted(
    ((spelling, english) for english, spellings in TERMS.items() for spelling in spellings),
    key=lambda pair: len(pair[0]),
    reverse=True,
)
_PATTERN = re.compile("|".join(re.escape(s) for s, _ in _SPELLINGS))
_LOOKUP = dict(_SPELLINGS)


def _replace(match: re.Match[str]) -> str:
    spelling = match.group(0)
    english = _LOOKUP[spelling]
    text = _PREFIX_KEEP.get(spelling, "") + english
    # Space the English term off from neighbouring Thai, as staff would write it.
    start, end = match.span()
    source = match.string
    before = " " if start > 0 and not source[start - 1].isspace() else ""
    after = " " if end < len(source) and not source[end].isspace() and source[end] not in ".,)?!" else ""
    return f"{before}{text}{after}"


def normalize_terms(text: str) -> str:
    """Replace known Thai-script spellings of English terms with the English term."""
    if not text:
        return text
    return re.sub(r"[ ]{2,}", " ", _PATTERN.sub(_replace, text)).strip()


def normalize_keeping_original(text: str) -> tuple[str, str | None]:
    """(normalised text, the original ASR text if normalisation changed anything, else None).

    The session stores both, so a reviewer can audit every term substitution against what the ASR heard."""
    original = (text or "").strip()
    normalised = normalize_terms(original)
    return normalised, (original if normalised != original else None)
