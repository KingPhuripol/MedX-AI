"""Install a local MedRec TH TMT–FEST crosswalk and its matching FEST release."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def install(mapping: Path, fest: Path, routes: Path, archive: Path, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / "fest"
        staged.mkdir()
        shutil.copyfile(mapping, staged / "tmt-fest-mapping.sqlite")
        shutil.copyfile(routes, staged / "ingredient-routes.json.gz")
        shutil.copyfile(archive, staged / archive.name)
        rules = staged / "fest-interactions.sqlite"
        if fest.suffix == ".gz":
            with gzip.open(fest, "rb") as source, rules.open("wb") as target:
                shutil.copyfileobj(source, target)
        else:
            shutil.copyfile(fest, rules)
        with closing(sqlite3.connect(rules.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            (name, source_sha), = db.execute("SELECT archive_filename, sha256 FROM source")
        with closing(sqlite3.connect(
            (staged / "tmt-fest-mapping.sqlite").resolve().as_uri() + "?mode=ro", uri=True,
        )) as db:
            meta = dict(db.execute("SELECT key, value FROM metadata"))
        if name != archive.name or source_sha != digest(staged / archive.name) or source_sha != meta["fest_sha256"]:
            raise ValueError("FEST archive, rule index and TMT crosswalk must use the same release.")
        if output.exists():
            if {p.name for p in output.iterdir()} == {p.name for p in staged.iterdir()} and all(
                digest(p) == digest(output / p.name) for p in staged.iterdir()
            ):
                print(f"Already installed: {name} and {meta['tmt_release']} in {output}")
                return
            raise FileExistsError(f"{output} already holds another bundle. Choose a new output directory.")
        staged.rename(output)
    print(f"Installed {name} and {meta['tmt_release']} in {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--fest", type=Path, required=True)
    parser.add_argument("--routes", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("data/pharma/fest"))
    args = parser.parse_args()
    install(args.mapping, args.fest, args.routes, args.archive, args.output)


if __name__ == "__main__":
    main()
