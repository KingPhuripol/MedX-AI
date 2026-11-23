"""Load and pair the local TMT catalogue, MedRec mapping and FEST release."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import xml.etree.ElementTree as ET
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from medx_contracts.medication_screening import FestInteraction, ScreeningReference
from medx_graph.nodes.ddinter import DDInterIndex
from medx_graph.nodes.fest import FestIndex, ProductMapping
from medx_graph.nodes.ingredient_routes import load_routes
from medx_graph.nodes.tmt import Catalogue

from .config import Settings

_DATA_DIR = Path(__file__).resolve().parents[3] / "data" / "pharma"
_FEST_FILES = ("tmt-fest-mapping.sqlite", "fest-interactions.sqlite", "ingredient-routes.json.gz")
_MAPPING_INPUTS = {
    "snapshot": "tpu_snapshot", "master": "master", "substances": "substances",
    "GPUtoTPU": "GPUtoTPU", "GPtoGPU": "GPtoGPU", "VTMtoGP": "VTMtoGP", "SUBStoVTM": "SUBStoVTM",
}


@dataclass(frozen=True)
class PharmacyReferences:
    catalogue: Catalogue | None = None
    fest: FestIndex | None = None
    ddinter: DDInterIndex | None = None


def _file_key(path: Path) -> tuple[Path, int, int]:
    stat = path.stat()
    return path, stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=4)
def _load_catalogue(key: tuple[Path, int, int]) -> Catalogue:
    return Catalogue(key[0].read_bytes())


@lru_cache(maxsize=2)
def _load_ddinter(key: tuple[Path, int, int]) -> DDInterIndex:
    return DDInterIndex(key[0].read_bytes())


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


@lru_cache(maxsize=4)
def _load_fest(keys: tuple[tuple[Path, int, int], ...], catalogue: Catalogue) -> FestIndex:
    mapping_file, fest_file, route_file = (key[0] for key in keys)
    with closing(_open(mapping_file)) as db:
        meta = dict(db.execute("SELECT key, value FROM metadata"))
        files = json.loads(meta["source_files_json"])
        if meta["tmt_release"] != catalogue.release or any(
            not catalogue.source_sha256.get(key) or catalogue.source_sha256[key] != files.get(source)
            for key, source in _MAPPING_INPUTS.items()
        ):
            raise ValueError("The TMT–FEST mapping was built against a different TMT input snapshot.")
        ingredients: dict[str, dict[str, str]] = defaultdict(dict)
        for tpu, code, name in db.execute("SELECT tpu, subs_id, name FROM ingredient"):
            ingredients[tpu][code] = name
        atcs: dict[str, set[str]] = defaultdict(set)
        for tpu, code in db.execute("SELECT tpu, atc FROM product_atc"):
            atcs[tpu].add(code)
        products = {
            tpu: ProductMapping(composition, ddi, form, route, ingredients[tpu], frozenset(atcs[tpu]))
            for tpu, composition, ddi, form, route in db.execute(
                "SELECT tpu, composition_status, ddi_status, fest_form, fest_route FROM product WHERE active_tmt=1"
            )
        }
        if products.keys() != catalogue.product_codes:
            raise ValueError("The active TMT product codes and TMT–FEST crosswalk do not agree.")

    with closing(_open(fest_file)) as db:
        source, = db.execute("SELECT archive_filename, sha256 FROM source").fetchall()
        release, sha256 = source
        if not sha256 or sha256 != meta["fest_sha256"] or sha256 != files.get("fest_zip"):
            raise ValueError("The TMT–FEST crosswalk and FEST rules come from different releases.")
        routes = load_routes(sha256, route_file.read_bytes())
        if routes is None:
            raise ValueError("The oral ingredient route index is invalid or belongs to a different FEST release.")
        unassessed = set()
        for (raw,) in db.execute("SELECT entry_xml FROM unassessed"):
            node = ET.fromstring(raw).find("{*}InteraksjonIkkeVurdert/{*}Atc")
            if node is None or not node.get("V"):
                raise ValueError("The FEST unassessed scope is invalid.")
            unassessed.add(node.attrib["V"])
        references: dict[str, list[ScreeningReference]] = defaultdict(list)
        for key, title, url in db.execute("SELECT rule_id, citation_no, url FROM citation ORDER BY rowid"):
            references[key].append(ScreeningReference(title=title, url=url))
        rules = {}
        for key, relevance, consequence, updated, raw in db.execute(
            "SELECT id, relevance_no, clinical_consequence_no, updated, entry_xml FROM rule"
        ):
            node = ET.fromstring(raw).find("{*}Interaksjon")
            if node is None:
                raise ValueError("A FEST rule is incomplete.")
            basis = node.find("{*}Kildegrunnlag")
            rules[key] = FestInteraction(
                rule_id=key, relevance=relevance or "", consequence=consequence, updated=updated,
                condition=node.findtext("{*}Situasjonskriterium"), mechanism=node.findtext("{*}Interaksjonsmekanisme"),
                source_basis=basis.get("DN") if basis is not None else None, references=references[key],
                matched_atcs=([], []),
            )
        memberships: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for key, side, atc in db.execute("SELECT rule_id, side, atc FROM atc_member ORDER BY rule_id, side, atc"):
            if key not in rules or side not in {1, 2}:
                raise ValueError("A FEST rule membership is invalid.")
            memberships[atc].append((key, side))
        if not rules or not memberships:
            raise ValueError("The FEST index is empty.")

    digest = hashlib.sha256(catalogue.fingerprint.encode())
    for path, _, _ in keys:
        with path.open("rb") as file:
            digest.update(hashlib.file_digest(file, "sha256").digest())
    return FestIndex(release, sha256, meta["mapping_version"], meta["mapping_sha256"], digest.hexdigest(),
                     products, rules, memberships, frozenset(unassessed), routes)


def load_pharmacy(settings: Settings) -> PharmacyReferences:
    default = _DATA_DIR / "tmt-catalogue.json"
    path = settings.tmt_catalogue_path or (default if default.is_file() else None)
    if path is None:
        if settings.ddinter_index_path is not None:
            raise ValueError("A DDInter index needs a local TMT catalogue.")
        if settings.fest_data_dir is not None:
            raise ValueError("A FEST reference directory needs a local TMT catalogue.")
        return PharmacyReferences()
    catalogue = _load_catalogue(_file_key(path))
    directory = settings.fest_data_dir or (path.parent / "fest")
    ddinter_path = settings.ddinter_index_path or (directory / "ddinter-index.json")
    ddinter = _load_ddinter(_file_key(ddinter_path)) if settings.ddinter_index_path or ddinter_path.is_file() else None
    fest = None
    if settings.fest_data_dir or any((directory / name).exists() for name in _FEST_FILES):
        fest = _load_fest(tuple(_file_key(directory / name) for name in _FEST_FILES), catalogue)
    return PharmacyReferences(catalogue, fest, ddinter)
