# TMT product matching and medication screening

MedX ports MedRec TH's product selection, exact-substance comparison and offline FEST
pair screening. The [donor source](https://github.com/Saltywan/Medication-Reconciliation/tree/00d075d02f0e3ad682d2fc1e47180f328afded05)
uses an evidence-linked draft and an explicit product selection before screening. MedX uses its
Case Graph and pharmacist checkpoint for review. [Donor catalogue search](https://github.com/Saltywan/Medication-Reconciliation/blob/00d075d02f0e3ad682d2fc1e47180f328afded05/backend/app/api/local_products.py) · [Donor screening logic](https://github.com/Saltywan/Medication-Reconciliation/blob/00d075d02f0e3ad682d2fc1e47180f328afded05/backend/app/services/local_screening.py)

## Get the reference data

TMT release **TMTRF20261116** is the only TMT release MedX uses. Download the installed bundle from
the team Drive folder ([Medx](https://drive.google.com/drive/folders/1gBUMECCGFYO7AymjRaLakF_-4WEVnqbV),
shared as "anyone with the link") from the repository root:

```sh
uv run scripts/fetch_pharma_data.py
```

The script uses gdown and writes `data/pharma/`: `tmt-catalogue.json`, the `fest/` bundle (TMT–FEST
crosswalk, FEST 2.5.1 rule and route indexes, the 11 Nov 2026 FEST archive, the DDInter index) and the
eight DDInter source CSVs in `ddinter-exports/`. The Drive copy is one archive split into 6 MiB parts,
because our upload tools are limited to about 7 MB per file. The script checks each part and the joined
archive against SHA-256 digests written in the script, refuses to overwrite a different `data/pharma/`,
and reports when the same bundle is already installed. `--with-tmt-source` also downloads the raw THIS
release `TMTRF20261116.zip` for a rebuild, and `--parts-dir` installs from parts downloaded by hand.
Restart the backend afterwards.

A new release means a new bundle: rebuild as below, upload the archive parts, and update the IDs and
digests in `scripts/fetch_pharma_data.py` in the same commit.

## Rebuild the reference data

From the MedX repository root, build the release with both release and bonus folders available
(extract `TMTRF20261116.zip`):

```sh
uv run scripts/build_tmt_catalogue.py /path/to/TMTRF20261116
```

The builder cross-checks active TPU, GPU, GP, VTM and SUBS links against the master workbooks.
The 16 November 2026 release provides 34,567 active TPUs, including 33,467 with complete
exact-substance composition. Ambiguous and complex compositions remain visible for review.

Install the **2026** MedRec crosswalk and the three matching files from the donor
`reference-data/fest-20261111` directory:

```sh
uv run --no-sync python scripts/install_fest_references.py \
  --mapping /path/to/tmt-fest-mapping.sqlite \
  --fest /path/to/fest-interactions.sqlite.gz \
  --routes /path/to/ingredient-routes.json.gz \
  --archive /path/to/FEST-prescriber-2.5.1-20261111.zip
```

The 2026 crosswalk is already in the Drive bundle. A new crosswalk can be generated with the
[MedRec mapping builder](https://github.com/Saltywan/Medication-Reconciliation/blob/00d075d02f0e3ad682d2fc1e47180f328afded05/tools/local_screening/build_catalog_mapping.py)
and its `--tmt-2026-root` mode; MedX loads only a crosswalk built from TMTRF20261116. At startup MedX checks all
TMT workbook fingerprints against the crosswalk and the FEST archive identifier against the rule
and ingredient-route indexes, so a crosswalk from another release stops startup. The local bundle
includes the original archive, SQLite rule index, crosswalk and oral-ingredient reference.

The backend loads `data/pharma/tmt-catalogue.json` and `data/pharma/fest/` on startup.
Compose mounts the directory read-only. Set `MEDX_TMT_DATA_DIR` for another host directory.
`MEDX_TMT_CATALOGUE_PATH` and `MEDX_FEST_DATA_DIR` provide explicit overrides inside the
backend. Use `--output` to prepare another complete bundle, point the backend at it, then restart.
Each new graph pins the catalogue and interaction indexes in its Pharma Provider revision. Historical
output reads retain their saved reports. Re-execution needs the original Provider revision.

Thai Medicines Terminology (TMT), release **TMTRF20261116**, is published by the Thai Health
Information Standards Development Center (THIS). The supplied release documents display a
CC BY-NC-ND 3.0 notice. The source workbooks and derived reference bundle stay local for this
noncommercial project. Git and the Docker build context exclude the data directory.
[THIS downloads](https://this.or.th/service/tmt/download/) · [CC BY-NC-ND 3.0](https://creativecommons.org/licenses/by-nc-nd/3.0/)

The FEST rule and ingredient indexes contain information from the Norwegian Medical Products
Agency (DMP/NOMA), made available under NLOD 2.0. The installed demo pins the 11 November 2026
prescriber archive. Review current source releases and validation requirements before a clinical
deployment. [DMP source and responsibilities](https://www.dmp.no/en/about-us/distribution-of-data-on-medicinal-products/electronic-prescription-support-system-fest/responsibility-when-using-fest) · [NLOD 2.0](https://data.norge.no/nlod/en/2.0)

### Add the public DDInter export

Place the official category CSVs together in a local directory and build the index:

```sh
uv run python scripts/install_ddinter_references.py \
  --source-dir data/pharma/ddinter-exports \
  --output data/pharma/fest/ddinter-index.json \
  --release 'DDInter 2.0 public CSV 2026-11-23'
```

The eight downloads checked on 23 November 2026 contain 1,939 drug IDs and 160,235 unique
pairs. Their SHA-256 digests match the files available from the original DDInter host. MedX
identifies this data as the **public CSV export**. The separately published database statistics
describe the larger online DDInter 2.0 resource. The CSVs supply pair IDs, names and severity.
The index preserves export fingerprints and uses unique exact normalized TMT ingredient names.
In TMTRF20261116, 16,973 of 34,567 active products mapped every ingredient by this method.
This measures name mapping. The pair report shows hits and gaps in the installed export.
The publisher provides the data under CC BY-NC-SA 4.0.
[DDInter 2.0 downloads](https://ddinter2.scbdd.com/download/) · [Statistics](https://ddinter2.scbdd.com/statistics/) · [Terms](https://ddinter2.scbdd.com/terms/)

Restart the backend after installation. `MEDX_DDINTER_INDEX_PATH` can point to an alternate
installed index. With an index present, each pair exposes the original FEST findings in
`interactions`, FEST coverage in `fest_status`, and DDInter findings and coverage in `ddinter`.
The pair's `status` summarizes coverage across the configured sources.

## Use the matcher and screening

- **`GET /medications/catalogue`** accepts `q` for brand, ingredient, full label or TPU code,
  plus optional `strength` and `form` filters. Queries recognize Thai numerals and unit
  abbreviations. The response gives active product candidates, exact labels and the TMT release.
- **`POST /medications/screen`** checks a staff-selected draft of up to 100 medication rows.
  Supply each row's ID and a medication with the selected `code`, `code_system: "tmt"`,
  `tmt_release` and label returned by the matcher. A recorded label strength or form is
  corroborated against the selected formulation. The response lists shared TMT substances,
  FEST rules and their conditions, and DDInter severity matches, with coverage for each source.
- **T3 pharmacist review.** Save the same selection in a new-order `MedicationList`. The
  `MedicationIssues.fest_screening` output checks active proposed orders against each other
  and against home medicines confirmed as taking. Use `supersedes_item_id` to replace an earlier
  order in the same encounter. Reports cite both the saved orders and the home review.

### Review home medicines

Save a complete `HomeMedicationReview` of up to 100 medicines through `POST /patients/{patient_id}/items` with
`source.kind: "staff_entry"`. Each entry contains a `medication` and a `current_use` of
`taking`, `on_hold`, `stopped`, or `unsure`. Use the TMT catalogue when confirming the
formulation. Set `expected_order: true` only when the documented plan for this encounter
calls for an order for a medicine the patient is taking.

T3 uses the latest review in the current encounter. A subsequent full review refreshes T3 if
orders already exist. The previous pending checkpoint leaves the live queue, while its graph
and outputs remain available. An uncertain medicine appears as unchecked. A clear formulation
match with the same route and equivalent FEST mapping counts once in the pair screen. New evidence after the
home review remains visible for confirmation. A possible omission requires an explicit
expectation and a resolvable medication identity. Ingredient overlap raises a substitution
question. The pharmacist records their decision in the refreshed report.

The donor demo pair, MAFORAN TPU `108354` and ASLAC-B TPU `250763`, exercises the supported oral
ingredient fallback. It returns **partial** coverage and source interaction rules. Each pair can
also be `potential`, `lookup_complete` or `unassessed`, depending on mapping, route and source
coverage. A completed lookup describes only the indexed FEST scope. Pharmacists review actual
exposure, patient applicability and the source conditions.

### Example pharmacy flow

1. Staff review the existing home and patient-reported medicines. A nurse, doctor or pharmacist
   records the assessed allergy history as a patient item. Use `data_type: "AllergyHistory"`,
   `source.kind: "staff_entry"` and `status` of `present`, `confirmed_none` or `unknown`.
   For `present`, send one product or ingredient name per `allergens` entry.
2. Staff confirm which home medicines the patient is taking. The doctor selects products with
   the TMT catalogue and saves a new-order medication list. T3 checks exact ingredient conflicts
   and screens the new orders and their pairs with confirmed home medicines against FEST and DDInter.
3. The pharmacist reviews the cited findings and records a checkpoint decision. T3 retains
   conflicting intake evidence and marks unknown allergy status for review. A later allergy
   entry is included the next time T3 runs, such as after a replacement order or a revised
   home review.

**A new allergy refreshes T3 (fixed 25 Nov 2026).** Saving an `AllergyHistory` after the
orders starts a new T3, just like an order replacement or a revised full home review. T3 reads
allergy histories from every visit, so an allergy recorded under an earlier visit refreshes the
patient's current visit (the one with orders) too, and every pending pharmacy review of the patient
that predates the allergy becomes stale, whichever visit it belongs to.
The save returns the new `graph_id`, the earlier pending report leaves the worklist, and signing
it returns `409 stale_pharmacy_review`. Before this fix the allergy save started nothing and the
earlier report, which didn't know the allergy, could still be signed. The
[synthetic visit walkthrough](clinical-front-door-walkthrough.md#t3--the-pharmacist-reviews-a-proposed-prescription)
shows the flow.

The synthetic integration case selected clarithromycin and simvastatin from TMT and recorded
clarithromycin in the allergy history. Both sources flagged the pair, DDInter reported
`Major`, and T3 linked the allergy conflict to the staff record and doctor's order.
