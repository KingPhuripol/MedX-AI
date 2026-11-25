"""Restore pinned sources. CT-RATE uses existing authorized Hugging Face access."""

import hashlib
import json
import os
import shutil
import tempfile
import urllib.request
from pathlib import Path

from huggingface_hub import RepoFile, hf_hub_download, list_repo_tree

ROOT = Path(__file__).resolve().parent
HF_DATASETS = "https://huggingface.co/datasets/"


def restore(item, dest):
    if "tree" in item:
        entries = list_repo_tree(
            item["repo"], item["tree"], recursive=True, repo_type="dataset", revision=item["revision"]
        )
        files = [
            {"path": f.path, "bytes": f.size, "sha256": f.lfs.sha256}
            for f in entries
            if isinstance(f, RepoFile) and f.path.endswith(".nii.gz")
        ]
        dest.write_text(json.dumps(sorted(files, key=lambda f: f["path"]), indent=1) + "\n")
    elif item["url"].startswith(HF_DATASETS):
        repo, reference = item["url"].removeprefix(HF_DATASETS).split("/resolve/", 1)
        rev, path = reference.split("/", 1)
        shutil.copyfile(hf_hub_download(repo, path, repo_type="dataset", revision=rev), dest)
    else:
        with urllib.request.urlopen(item["url"], timeout=120) as response, dest.open("wb") as out:
            shutil.copyfileobj(response, out)


def main():
    sources = ROOT / "source"
    sources.mkdir(exist_ok=True)
    assets = json.loads((ROOT / "sources.lock.json").read_text())
    for name, item in assets.items():
        dest = sources / name
        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() == item["sha256"]:
            continue
        with tempfile.TemporaryDirectory(dir=sources) as tmp:
            downloaded = Path(tmp) / name
            restore(item, downloaded)
            if hashlib.sha256(downloaded.read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError(f"Unexpected source bytes for {name}")
            os.replace(downloaded, dest)
    print(f"Verified {len(assets)} source artifacts")


if __name__ == "__main__":
    main()
