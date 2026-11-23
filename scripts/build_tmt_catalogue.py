# /// script
# requires-python = ">=3.12"
# dependencies = ["xlrd>=2.0.2,<3"]
# ///
"""Build MedX's local catalogue from an authorised THIS release.

The composition traversal and coverage checks come from MedRec TH's
tools/local_screening/build_catalog_mapping.py. No FEST data is needed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import xlrd

# Retain MedRec TH's conservative review boundary for aggregate and complex substances.
AGGREGATES = frozenset({
    "amino acid", "amino acids", "artificial saliva solution", "bacterial lysate",
    "balanced and isotonic ringer's acetate", "bioflavonoids", "carbohydrates", "carotenoid",
    "compound cardamom tincture", "compound gentian tincture", "compound rhubarb tincture",
    "compound tinospora tincture", "deproteinised dialysate of calf blood", "electrolytes",
    "essential keto acids", "essential phospholipids", "factor ix complex", "haemodialysate",
    "ethyl esters of iodized fatty acids of poppy seed oil", "lipids", "medium chain triglycerides",
    "natural mixed carotenoids", "omega-3 acid triglycerides", "ossein mineral complex", "phenolic compound",
    "phospholipid-ptc", "protein", "protein hydrolysates", "talbot's solution", "trace elements", "vitamin b complex",
})
COMPLEX = re.compile(r"\b(vaccin\w*|extracts?|multivitamins?|probiotics?|mixtures?|combinations?|allergens?)\b")


def norm(value: str) -> str:
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def workbook(path: Path, *required: str):
    sheet = xlrd.open_workbook(path).sheet_by_index(0)
    headers = sheet.row_values(0)
    missing = set(required) - set(headers)
    if missing or len(headers) != len(set(headers)):
        raise ValueError(f"{path.name}: missing columns {sorted(missing)} or duplicate headers")
    for index in range(1, sheet.nrows):
        raw = sheet.row_values(index)
        if any(raw):
            yield {
                key: str(int(value)) if isinstance(value, float) and value.is_integer() else str(value).strip()
                for key, value in zip(headers, raw, strict=True)
            }


def index(rows, key: str) -> dict[str, dict]:
    indexed = {}
    for row in rows:
        code = row[key]
        if not code.isascii() or not code.isdecimal() or code in indexed:
            raise ValueError(f"Invalid or duplicate code in {key}")
        indexed[code] = row
    return indexed


def composition(code: str, generic: str, links: list[dict], substances: dict[str, str]):
    gpu = None
    for relation in links[:-1]:
        parents = relation.get(code, ())
        if len(parents) != 1:
            return gpu, "ambiguous_or_missing_product_chain", []
        code, = parents
        if gpu is None:
            gpu = code
    ids = sorted(links[-1].get(code, ()))
    if not ids or any(code not in substances for code in ids):
        return gpu, "missing_substance_links", []
    parts = [(code, substances[code]) for code in ids]
    written = sorted(norm(name) for name in generic.split(" + "))
    if sorted(norm(name) for _, name in parts) != written:
        return gpu, "master_graph_disagreement", []
    if any(name in AGGREGATES or COMPLEX.search(name) for name in written):
        return gpu, "complex_substance_needs_review", []
    return gpu, "complete", parts


def build(root: Path, release: str) -> dict:
    if not re.fullmatch(r"TMTRF[0-9]{8}", release):
        raise ValueError("Release must be TMTRF followed by its YYYYMMDD date")
    date = release.removeprefix("TMTRF")
    bonus = root / f"{release}_BONUS"
    paths = {
        "snapshot": root / release / f"{release}_SNAPSHOT.xls",
        "master": bonus / f"MasterTMT_{date}.xls",
        "substances": bonus / "Concept" / f"SUBS{date}.xls",
    }
    links = []
    for parent, child in (("GPU", "TPU"), ("GP", "GPU"), ("VTM", "GP"), ("SUBS", "VTM")):
        name = f"{parent}to{child}"
        paths[name] = bonus / "Relationship" / f"{name}{date}.xls"
        relation: defaultdict[str, set[str]] = defaultdict(set)
        for row in workbook(paths[name], f"{child}ID"):
            parent_code = row.get(f"{parent}ID") or (row.get("STID") if parent == "SUBS" else None)
            if not parent_code:
                raise ValueError(f"{paths[name].name}: missing {parent} ID")
            relation[row[f"{child}ID"]].add(parent_code)
        links.append(relation)
    active = index(workbook(paths["snapshot"], "TMTID(TPU)", "FSN"), "TMTID(TPU)")
    fields = ("TPUCode", "TradeName", "ActiveIngredient", "Strength", "Dosageform", "FSN")
    master = index(workbook(paths["master"], *fields), "TPUCode")
    substances = {
        key: row["FSN"].removesuffix(" (SUBS)")
        for key, row in index(workbook(paths["substances"], "TMTID(SUBS)", "FSN"), "TMTID(SUBS)").items()
    }
    if not active or not set(active) <= set(master):
        raise ValueError("Active snapshot is empty or contains codes outside its release master")
    products = []
    for tpu in sorted(active, key=int):
        row = master[tpu]
        gpu, coverage, parts = composition(tpu, row["ActiveIngredient"], links, substances)
        products.append({
            "tpu": tpu, "gpu": gpu, "label": row["FSN"], "trade_name": row["TradeName"],
            "generic_name": row["ActiveIngredient"], "strength": row["Strength"], "form": row["Dosageform"],
            "coverage": coverage, "substances": parts,
        })
    hashes = {}
    for name, path in paths.items():
        with path.open("rb") as source:
            hashes[name] = hashlib.file_digest(source, "sha256").hexdigest()
    return {
        "schema": 1, "release": release, "source_sha256": hashes,
        "publisher": "Thai Health Information Standards Development Center (THIS)",
        "products": products,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("--release", default="TMTRF20261116")
    parser.add_argument("--output", type=Path, default=Path("data/pharma/tmt-catalogue.json"))
    args = parser.parse_args()
    catalogue = build(args.release_dir, args.release)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as directory:
        staged = Path(directory) / args.output.name
        staged.write_text(json.dumps(catalogue, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        staged.replace(args.output)
    counts = Counter(product["coverage"] for product in catalogue["products"])
    print(f"{args.release}: {sum(counts.values()):,} active TPUs, {counts['complete']:,} with exact substances")
    print(args.output)


if __name__ == "__main__":
    main()
