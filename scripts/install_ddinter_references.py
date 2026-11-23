"""Build a local, versioned DDInter 2.0 index from the official category CSV exports."""

import argparse
import csv
import hashlib
import io
import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile


def build(source_dir: Path, release: str) -> dict:
    drugs = {}
    pairs = {}
    hashes = {}
    for path in sorted(source_dir.glob("*.csv")):
        raw = path.read_bytes()
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        if set(reader.fieldnames or []) != {"DDInterID_A", "Drug_A", "DDInterID_B", "Drug_B", "Level"}:
            raise ValueError(f"Unexpected DDInter columns in {path.name}")
        hashes[path.name] = hashlib.sha256(raw).hexdigest()
        for row in reader:
            ids = []
            for side in ("A", "B"):
                drug_id, name = row["DDInterID_" + side].strip(), row["Drug_" + side].strip()
                if not re.fullmatch(r"DDInter\d+", drug_id) or not name or drugs.setdefault(drug_id, name) != name:
                    raise ValueError(f"Invalid or inconsistent drug at {path.name}:{reader.line_num}")
                ids.append(drug_id)
            level = row["Level"].strip()
            key = tuple(sorted(ids))
            if not level or pairs.setdefault(key, level) != level:
                raise ValueError(f"Inconsistent severity at {path.name}:{reader.line_num}")
    if not pairs or not release.strip():
        raise ValueError("A DDInter release and populated category files are required")
    return {"schema": 1, "release": release, "source_sha256": hashes, "drugs": drugs,
            "pairs": [[a, b, level] for (a, b), level in sorted(pairs.items())]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--release", required=True)
    args = parser.parse_args()
    data = build(args.source_dir, args.release)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=args.output.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            json.dump(data, out, sort_keys=True, separators=(",", ":"))
            out.flush()
            temp.chmod(0o644)
            temp.replace(args.output)
        finally:
            temp.unlink(missing_ok=True)
    print(f"{len(data['drugs'])} drugs and {len(data['pairs'])} unique pairs in {args.output}")


if __name__ == "__main__":
    main()
