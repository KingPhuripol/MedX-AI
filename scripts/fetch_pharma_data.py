# /// script
# requires-python = ">=3.12"
# dependencies = ["gdown>=5.2,<6"]
# ///
"""Download the installed MedX pharmacy reference bundle (TMT 2026, FEST, DDInter) from the team Drive.

The bundle is the exact `data/pharma/` directory the backend loads: the TMTRF20261116 catalogue, the
TMT–FEST crosswalk, the FEST 2.5.1 (11 Nov 2026) rule and route indexes with their source archive, and
the DDInter 2.0 index with its source CSVs. Drive limits uploads from our tools to about 7 MB, so the
archive is stored in parts. Every part and the joined archive are checked against SHA-256 digests.

    uv run scripts/fetch_pharma_data.py                    # into data/pharma
    uv run scripts/fetch_pharma_data.py --with-tmt-source  # also the raw TMTRF20261116.zip, for rebuilds
    uv run scripts/fetch_pharma_data.py --parts-dir DIR    # offline: parts already downloaded into DIR

The Drive folder must be shared as "anyone with the link". Data stays out of git.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import tarfile
import tempfile
from pathlib import Path

FOLDER = "https://drive.google.com/drive/folders/1gBUMECCGFYO7AymjRaLakF_-4WEVnqbV"
BUNDLE = "medx-pharma-TMTRF20261116.tar.gz"
BUNDLE_SHA256 = "43ba558ed7eec7fb8867823f82ec426180579797570b3d5ea9488d58f292a2de"
# (Drive file id, SHA-256) of BUNDLE.part0, .part1, ... in order.
PARTS = (
    ("1cU6rzQ6S0HFWHVw5MO7gtm1RAWo2bo9E", "a666b8f76c07adcdae8a3a4a3a9fe60f8362324b2f7455b4663f40dcc2ededf5"),
    ("1bZQH01w6OSLBByqiZvU_lwiw5b8uQ0Yu", "749102ba860c731c9cb8fd14e66965d5806009f5279ac10e120a94c60a8c6e4c"),
    ("11PcqS8p8tWpGWrrOuH1KsjJbN-e-Hdnv", "7a9067f5de8f7ec638c7706e048199a079014ae6d8211740f5435cb284a1fed7"),
    ("1ZwHKdf06o-Hc4aScO99cLHf8PUUa_f5b", "af0e37b4b5ba9696e224b231d93cdea3483a2d70805666eceea6e2d42d5f1bff"),
    ("1PzREOfzy9T7-rBT9Hym3C9Cic_opK5i9", "52eee80c7f8735eae70e46cd38d5973319bae9accf21032a40bd5af95b96f21a"),
    ("1x50bJmXLYMdWhv87qUo0NiZhezdXNrkH", "dc99ab3d1cbbc346f281e856b35d2dfd9e6ea24c1b059bc2eaa300dc025f04f4"),
)
TMT_SOURCE = ("TMTRF20261116.zip", "1zyzjmvfNyKSjh2zSDk1PByy37L1zwyb8",
              "082240b7dc733f0db6c0cac3d05eceaa84a22eee7ea63d173e5229ee6402144a")
EXPECTED = frozenset({
    "tmt-catalogue.json",
    "fest/tmt-fest-mapping.sqlite", "fest/fest-interactions.sqlite", "fest/ingredient-routes.json.gz",
    "fest/FEST-prescriber-2.5.1-20261111.zip", "fest/ddinter-index.json",
    *(f"ddinter-exports/ddinter_downloads_code_{c}.csv" for c in "ABDHLPRV"),
})


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def fetch(file_id: str, sha256: str, target: Path) -> None:
    import gdown  # only needed when downloading

    if not (target.is_file() and digest(target) == sha256):
        try:
            done = gdown.download(id=file_id, output=str(target), quiet=False)
        except gdown.exceptions.FileURLRetrievalError:
            done = None
        if done is None:
            raise SystemExit(f"Could not download {target.name}. Is {FOLDER} shared as 'anyone with the link'?")
    if digest(target) != sha256:
        raise ValueError(f"{target.name} does not match its SHA-256; the Drive copy changed or the download broke.")


def files_of(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): digest(p) for p in root.rglob("*") if p.is_file()}


def install(output: Path, parts_dir: Path | None) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        work = Path(temporary)
        bundle = work / BUNDLE
        with bundle.open("wb") as joined:
            for index, (file_id, sha256) in enumerate(PARTS):
                name = f"{BUNDLE}.part{index}"
                part = work / name
                if parts_dir is not None:
                    shutil.copyfile(parts_dir / name, part)
                fetch(file_id, sha256, part)
                with part.open("rb") as source:
                    shutil.copyfileobj(source, joined)
                part.unlink()
        if digest(bundle) != BUNDLE_SHA256:
            raise ValueError(f"The joined {BUNDLE} does not match its SHA-256.")
        staged = work / "pharma"
        with tarfile.open(bundle) as archive:
            archive.extractall(staged, filter="data")
        staged_files = files_of(staged)
        if staged_files.keys() != EXPECTED:
            raise ValueError(f"Unexpected bundle contents: {sorted(staged_files.keys() ^ EXPECTED)}")
        if output.exists():
            if files_of(output) == staged_files:
                print(f"Already installed in {output}")
                return
            raise FileExistsError(f"{output} holds other files. Move it aside, then rerun.")
        staged.rename(output)
    print(f"Installed TMTRF20261116, FEST 2.5.1 (2026-11-11) and DDInter 2.0 in {output}. Restart the backend.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, default=Path("data/pharma"))
    parser.add_argument("--parts-dir", type=Path, help="Use parts already downloaded into this directory")
    parser.add_argument("--with-tmt-source", action="store_true",
                        help="Also fetch the raw THIS release ZIP for scripts/build_tmt_catalogue.py")
    args = parser.parse_args()
    install(args.output, args.parts_dir)
    if args.with_tmt_source:
        name, file_id, sha256 = TMT_SOURCE
        target = args.output.parent / name
        fetch(file_id, sha256, target)
        print(f"Raw TMT release in {target}")


if __name__ == "__main__":
    main()
