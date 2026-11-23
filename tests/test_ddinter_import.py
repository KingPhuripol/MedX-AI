"""The offline importer pins source bytes and refuses conflicting exports."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path


def test_offline_import_preserves_provenance_and_previous_output_on_conflict(tmp_path):
    source = tmp_path / "exports"
    source.mkdir()
    header = "DDInterID_A,Drug_A,DDInterID_B,Drug_B,Level\n"
    a = source / "a.csv"
    a.write_text(header + "DDInter1,One,DDInter2,Two,Moderate\n")
    b = source / "b.csv"
    b.write_text(header + "DDInter2,Two,DDInter1,One,Moderate\n")
    dest = tmp_path / "index.json"
    script = Path(__file__).resolve().parents[1] / "scripts" / "install_ddinter_references.py"
    command = [sys.executable, str(script), "--source-dir", str(source), "--output", str(dest), "--release", "fixture"]
    subprocess.run(command, check=True)
    original = dest.read_bytes()
    data = json.loads(original)
    assert data["pairs"] == [["DDInter1", "DDInter2", "Moderate"]]
    assert data["source_sha256"] == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b)}
    b.write_text(header + "DDInter2,Two,DDInter1,One,Minor\n")
    failure = subprocess.run(command, check=False, capture_output=True)
    assert failure.returncode != 0 and b"Inconsistent severity" in failure.stderr and dest.read_bytes() == original
