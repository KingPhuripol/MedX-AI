"""Verify the pinned benchmark releases and build separate input and evaluator files."""

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import Path
from zipfile import ZipFile

import pyarrow.parquet as pq
from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "source"
MEDXPERTQA_IMAGES_SHA256 = "ca5d539b9ee18861cc73cf1dc249916e3989de6810130ed68975b43809e25500"
counts = {}
audits = {}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def json_rows(name):
    return [json.loads(line) for line in (SOURCE / name).read_text().splitlines()]


def csv_rows(name):
    with (SOURCE / name).open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def release(name, examples, expected):
    require(len(examples) == expected, f"{name}: observed {len(examples)}, expected {expected}")
    inputs, keys = [], []
    for uid, group, model_input, reference in examples:
        inputs.append({"id": uid, **model_input})
        keys.append({"id": uid, "group": group, **reference})
    require(len({row["id"] for row in inputs}) == expected, f"{name}: repeated ID")
    write_jsonl(ROOT / "inputs" / (name + ".jsonl"), inputs)
    write_jsonl(ROOT / "keys" / (name + ".jsonl"), keys)
    counts[name] = {"items": expected, "groups": len({row["group"] for row in keys})}


def language():
    rows = pq.read_table(SOURCE / "wangchan-paper-test.parquet").to_pylist()
    require(len(rows) == 6916, "Wrong paper release")
    medical = [r for r in rows if r["Domain"] == "Medical"]
    audits["wangchan_task_counts"] = dict(Counter(r["Task_type"] for r in medical))
    release(
        "wangchan-medical",
        [
            (
                r["ID"],
                r["ID"],
                {"instruction": r["Instruction"], "input": r["Input"]},
                {"output": r["Output"], "task_type": r["Task_type"], "license": r["License"]},
            )
            for r in medical
        ],
        1714,
    )

    synur = json_rows("synur-test.jsonl")
    release(
        "synur",
        [(r["id"], r["id"], {"transcript": r["transcript"]}, {"observations": r["observations"]}) for r in synur],
        199,
    )

    rows = json_rows("belebele-th.jsonl")
    release(
        "belebele-th",
        [
            (
                f"be-{i}",
                r["link"],
                {
                    k: r[k]
                    for k in ("flores_passage", "question", "mc_answer1", "mc_answer2", "mc_answer3", "mc_answer4")
                },
                {"correct_answer_num": r["correct_answer_num"], "question_number": r["question_number"]},
            )
            for i, r in enumerate(rows, 1)
        ],
        900,
    )

    answers = {}
    for lang in ("th", "en"):
        with (SOURCE / f"mgsm-{lang}.tsv").open(newline="") as file:
            rows = list(csv.reader(file, delimiter="\t"))
        answers[lang] = [answer for question, answer in rows]
        release(
            f"mgsm-{lang}",
            [
                (f"mg-{lang}-{i}", f"mg-{i}", {"question": question}, {"answer": answer})
                for i, (question, answer) in enumerate(rows, 1)
            ],
            250,
        )
    require(answers["th"] == answers["en"], "MGSM language alignment failed")

    rows = json_rows("math500-test.jsonl")
    release(
        "math500",
        [
            (
                r["unique_id"],
                r["unique_id"],
                {"problem": r["problem"]},
                {"answer": r["answer"], "subject": r["subject"], "level": r["level"]},
            )
            for r in rows
        ],
        500,
    )

    rows = json_rows("ifeval-en.jsonl")
    release(
        "ifeval-en",
        [
            (
                r["key"],
                r["key"],
                {"prompt": r["prompt"]},
                {"instruction_id_list": r["instruction_id_list"], "kwargs": r["kwargs"]},
            )
            for r in rows
        ],
        541,
    )


def clinical_qa():
    letters = "ABCD"
    source = pq.read_table(SOURCE / "medqa-test.parquet").to_pylist()
    harness = json_rows("medqa-harness-test.json")
    require(len(source) == len(harness) == 1273, "Wrong MedQA four-option test split")
    examples = []
    for i, (row, check) in enumerate(zip(source, harness, strict=True)):
        uid = f"test-{i:05d}"
        options = {option["key"]: option["value"] for option in row["options"]}
        answer = row["answer_idx"]
        require(
            len(row["options"]) == len(letters)
            and list(options) == list(letters)
            and answer in options
            and options[answer] == row["answer"]
            and check["id"] == uid
            and check["sent1"] == row["question"]
            and check["sent2"] == ""
            and [check[f"ending{n}"] for n in range(4)] == list(options.values())
            and check["label"] == letters.index(answer),
            f"MedQA source/harness mismatch at {uid}",
        )
        examples.append(
            (uid, uid, {"question": row["question"], "options": options}, {"answer": answer, "options": list(letters)})
        )
    release("medqa-usmle-4", examples, 1273)
    audits["medqa_usmle_4_harness_aligned"] = len(examples)

    for subset, prefix, letters, expected in (("text", "Text", "ABCDEFGHIJ", 2450), ("mm", "MM", "ABCDE", 2000)):
        examples = []
        question_types = Counter()
        image_counts = Counter()
        images = set()
        choices_differ = 0
        panel = f"medxpertqa-{subset}"
        for row in json_rows(f"{panel}-test.jsonl"):
            uid, question, options, answer = (row[k] for k in ("id", "question", "options", "label"))
            require(
                re.fullmatch(rf"{prefix}-\d+", uid) and list(options) == list(letters) and answer in options,
                f"Invalid MedXpertQA record {uid}",
            )
            _, separator, rendered = question.partition("\nAnswer Choices: ")
            require(separator and rendered, f"Missing authored answer choices at {uid}")
            choices_differ += rendered != " ".join(f"({k}) {v}" for k, v in options.items())
            model_input = {"question": question, "options": options}
            if subset == "mm":
                refs = row["images"]
                require(
                    refs and all(re.fullmatch(r"MM-\d+-[a-z]\.(jpeg|png|JPG)", name) for name in refs),
                    f"Invalid MedXpertQA image references at {uid}",
                )
                images.update(refs)
                image_counts[len(refs)] += 1
                model_input["images"] = refs
            reference = {"answer": answer, "options": list(letters)}
            reference.update({k: row[k] for k in ("medical_task", "body_system", "question_type")})
            question_types[row["question_type"]] += 1
            examples.append((uid, uid, model_input, reference))
        release(panel, examples, expected)
        detail = {"question_types": dict(question_types), "rendered_choices_differ_from_options": choices_differ}
        if subset == "mm":
            detail.update(
                {
                    "questions_by_image_count": {str(k): count for k, count in sorted(image_counts.items())},
                    "unique_image_references": len(images),
                }
            )
        audits[panel] = detail


def verify_medxpertqa_images(archive):
    with archive.open("rb") as stream:
        require(
            hashlib.file_digest(stream, "sha256").hexdigest() == MEDXPERTQA_IMAGES_SHA256,
            "Wrong bytes: MedXpertQA image archive",
        )
    refs = {name for row in json_rows("medxpertqa-mm-test.jsonl") for name in row["images"]}
    with ZipFile(archive) as images:
        members = Counter(images.namelist())
        for name in sorted(refs):
            member = f"images/{name}"
            require(members[member] == 1, f"Missing or repeated MedXpertQA image {name}")
            with images.open(member) as stream, Image.open(stream) as image:
                image.load()
    print(f"Verified and decoded {len(refs)} MedXpertQA test images")


def charts():
    originals = {}
    for split in ("human", "augmented"):
        originals[split + "_test"] = Counter(
            (r["imgname"], r["query"], str(r["label"]))
            for r in json.loads((SOURCE / f"chartqa-{split}.json").read_text())
        )
    checked = {split: Counter() for split in originals}
    examples = []
    by_name = {}
    media = ROOT / "media" / "charts"
    media.mkdir(exist_ok=True, parents=True)
    for i, row in enumerate(pq.read_table(SOURCE / "chartqa-test.parquet").to_pylist(), 1):
        name = row["image"]["path"]
        require(Path(name).name == name and name.endswith(".png"), "Unexpected ChartQA image path")
        split = row["type"]
        checked[split][(name, row["question"], row["answer"])] += 1
        blob = row["image"]["bytes"]
        digest = hashlib.sha256(blob).hexdigest()
        if name not in by_name:
            with Image.open(io.BytesIO(blob)) as img:
                img.load()
            (media / name).write_bytes(blob)
            by_name[name] = digest
        require(by_name[name] == digest, "Different images share a ChartQA filename")
        examples.append(
            (
                f"chart-{i}",
                digest,
                {"image": f"media/charts/{name}", "question": row["question"]},
                {"answer": row["answer"], "subset": split},
            )
        )
    require(checked == originals, "Questions/answers/media identifiers differ from the authors' test release")
    release("chartqa", examples, 2500)
    audits["chartqa_by_split"] = {s: sum(v.values()) for s, v in checked.items()}


def imaging():
    labels = ("Atelectasis", "Cardiomegaly", "Consolidation", "Edema", "Pleural Effusion")
    studies = {r["Study"].removeprefix("CheXpert-v1.0/"): r for r in csv_rows("chexpert-test.csv")}
    examples = []
    for r in json_rows("chexpert-frontal-index.jsonl"):
        path = Path(r["id"])
        require(path.name.endswith("_frontal.jpg"), "Lateral in CXR index")
        study = str(path.parent)
        official = {k: int(studies[study][k]) for k in labels}
        nv = {a.strip() for a in r["solution"].split(",")}
        require(all((k in nv) == bool(v) for k, v in official.items()), "Five-label mismatch")
        examples.append(
            (
                str(path),
                path.parts[1],
                {"image": str(path), "question": r["conversations"][0]["value"]},
                {"study": study, "findings": official},
            )
        )
    require(len(studies) == len({r[3]["study"] for r in examples}) == 500, "Incomplete CXR cohort")
    release("chexpert-frontal", examples, 518)

    label_rows = csv_rows("ct-labels.csv")
    labels_ct = {r["VolumeName"]: r for r in label_rows}
    excluded = {Path(line).name for line in (SOURCE / "ct-non-chest.txt").read_text().splitlines()}
    files = json.loads((SOURCE / "ct-fixed-inventory.json").read_text())
    raw_ids = {Path(r["path"]).name for r in files}
    metadata = csv_rows("ct-metadata.csv")
    require(len(label_rows) == len(raw_ids) == len(files) == 3039 and len(excluded) == 37, "CT release count")
    require(
        set(labels_ct) == raw_ids == {r["VolumeName"] for r in metadata} and excluded <= raw_ids,
        "Incomplete CT-RATE metadata join",
    )
    rows = []
    total_bytes = 0
    for item in files:
        path = Path(item["path"])
        if path.name in excluded:
            continue
        require(re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) is not None, "Missing CT hash")
        ref = {k: int(v) for k, v in labels_ct[path.name].items() if k != "VolumeName"}
        require(len(ref) == 18 and set(ref.values()) <= {0, 1}, "CT label panel")
        rows.append(
            (
                path.name,
                path.parts[-3],
                {"volume": str(path)},
                {"findings": ref, "study": path.parts[-2], "sha256": item["sha256"], "bytes": item["bytes"]},
            )
        )
        total_bytes += item["bytes"]
    release("ct-rate-v2", rows, 3002)
    require(counts["ct-rate-v2"]["groups"] == 1304 and len({r[3]["study"] for r in rows}) == 1564, "CT grouping")
    audits["ct_bytes"] = total_bytes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-medxpertqa-images", type=Path, metavar="ARCHIVE",
        help="verify the pinned authors' ZIP and decode all MM test images",
    )
    args = parser.parse_args()
    for name, item in json.loads((ROOT / "sources.lock.json").read_text()).items():
        require(hashlib.sha256((SOURCE / name).read_bytes()).hexdigest() == item["sha256"], f"Wrong bytes: {name}")
    for area in ("inputs", "keys"):
        (ROOT / area).mkdir(exist_ok=True)
    language()
    clinical_qa()
    charts()
    imaging()
    paths = sorted(path for area in ("inputs", "keys") for path in (ROOT / area).glob("*.jsonl"))
    lock = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    expected = json.loads((ROOT / "panel-lock.json").read_text())
    require(lock == expected, "Rendered files differ from panel-lock.json")
    expected_audit = json.loads((ROOT / "audit.json").read_text())
    require({"panels": counts, **audits} == expected_audit, "Cohort counts differ from audit.json")
    if args.verify_medxpertqa_images:
        verify_medxpertqa_images(args.verify_medxpertqa_images)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()
