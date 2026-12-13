# Germ-cell reference questions

`input/questions-germ-cell.yaml` is a separately runnable ten-question set. It checks primary mediastinal seminoma retrieval, primary versus metastatic site, patient versus specimen histology, the limits of a four-patient subgroup, treatment timing, and its relationship to recorded resistance. Three more questions cover overlap, chromosome arm counts and specimens outside the strict screen. The main benchmark is unchanged.

```sh
uv run cbioportal-mcp-qa run --questions-file input/questions-germ-cell.yaml --questions 3001-3010
```

That command calls the configured agent and consumes its account's credits. The first seven question references were checked against public clinical files on **2026-12-05**; no deployed-agent results are included or claimed here. Check the live deployment's data before publishing benchmark scores against these fixed references.

## Recompute the reference without model credentials

The source is [gct_msk_2016 in DataHub](https://github.com/cBioPortal/datahub/tree/master/public/gct_msk_2016). The patient and sample files use Git LFS; raw GitHub may return pointer files. Download their actual contents through Git LFS or GitHub's media endpoint:

```sh
curl -fL https://media.githubusercontent.com/media/cBioPortal/datahub/master/public/gct_msk_2016/data_clinical_patient.txt -o /tmp/gct-patient.tsv
curl -fL https://media.githubusercontent.com/media/cBioPortal/datahub/master/public/gct_msk_2016/data_clinical_sample.txt -o /tmp/gct-sample.tsv
uv run python input/germ-cell/verify_reference.py /tmp/gct-patient.tsv /tmp/gct-sample.tsv
```

The verifier requires the exact SHA-256 objects published by DataHub when reviewed, checks unique IDs and a complete patient/sample join, and recomputes the aggregate counts in `reference.json`. It emits no patient identifiers. If the source changes, review the data and update the hashes, counts, question references and `checked` date together. Do not copy new counts blindly.

`PRIMARY_SITE` and `METASTATIC_SITE` are sample-file attributes; `OVERALL_PATIENT_HISTOLOGY` is in the patient file. They join on `PATIENT_ID`. All 180 patients currently have one sample each. For the mediastinal-primary split, use overall patient histology. `ONCOTREE_CODE` is a separate specimen classification: 55 samples carry SEM, while 46 patients have overall histology SEM. Neither number replaces the four-patient primary-mediastinal-seminoma subset.

The [original study](https://pmc.ncbi.nlm.nih.gov/articles/PMC5477828/) also distinguishes four mediastinal seminomas from 18 mediastinal nonseminomas. Cohort selection and small subgroup size limit biological inference. This benchmark tests correct research answers, not diagnosis or treatment selection.

## Treatment timing references

Questions 3005–3007 keep specimen timing separate from patient resistance status.
The pinned files contain 113 pre-treatment specimens (37 resistant, 76 sensitive),
66 post-treatment specimens (all resistant), and one specimen with unknown timing
(resistant). There is one specimen per patient, so these are not paired pre/post
measurements. Recompute these cells with the verifier above; a post-treatment
association is not by itself a validated pretreatment predictor. This selected
cohort does not estimate the population frequency of chemotherapy resistance.

## Discover and compare public cohorts

`compare_cohorts.py` uses only Python's standard library and the public
cbioportal.org REST API. It does not call an LLM, require a database login or
consume agent credits. It does not change the benchmark or server deployment.

```sh
python input/germ-cell/compare_cohorts.py --snapshot-dir /tmp/gct-snapshot discover
python input/germ-cell/compare_cohorts.py --snapshot-dir /tmp/gct-snapshot compare \
  --study gct_msk_2016 --study gct_msk_2020 \
  --study tgct_tcga --study tgct_tcga_pan_can_atlas_2018 \
  --study nsgct_tcga_gdc --study makeanimpact_ccr_2023 > /tmp/gct-comparison.json
# Replay the same captured responses without network access:
python input/germ-cell/compare_cohorts.py --snapshot-dir /tmp/gct-snapshot --offline compare \
  --study gct_msk_2016 --study gct_msk_2020 \
  --study tgct_tcga --study tgct_tcga_pan_can_atlas_2018 \
  --study nsgct_tcga_gdc --study makeanimpact_ccr_2023 > /tmp/gct-replay.json
cmp /tmp/gct-comparison.json /tmp/gct-replay.json
```

Discovery searches study metadata for germ-cell, seminoma and testicular terms.
It finds candidates, not a complete disease-specific registry: pan-cancer studies
may contain relevant cases without naming them, and a mixed study can include
other diseases. Comparison requires explicit study IDs and describes **whole
selected studies**, not an automatically extracted germ-cell or seminoma cohort.

The report includes patient and sample denominators, patients without samples,
available clinical fields and molecular profiles, and distributions for selected
histology, origin, timing and outcome fields. Missing attributes are marked
unavailable, not zero. Unknown values stay separate. It reports the primary
mediastinal subgroup by overall patient histology only when both documented
fields are available. Absence of those fields does not mean absence of cases.
Profile listings do not establish per-gene measurement coverage.

Each API response is captured with its URL, UTC acquisition time, total-count
header when available, and SHA-256 in `manifest.json`. Pagination is explicit;
repeated pages, truncated totals, duplicate entities and conflicting clinical
values fail instead of producing a partial report. Replay verifies response
checksums and never falls back to the network. The manifest fingerprint is in
the report. Captures are assembled over multiple requests, not an atomic server
snapshot. Start a **new directory** for a fresh capture: existing responses are
reused, including their original acquisition times.

Snapshot files contain public patient/sample identifiers and clinical records.
Keep them outside the repository; the tool's report contains aggregates only.
Sharing a report plus its snapshot manifest identifies its sources; replay also
requires the captured response files. No raw clinical records are bundled here.

### Possible overlap and reviewed identity mappings

The report compares patient-ID and sample-ID strings for each pair of studies.
Matches may indicate shared people or namespace collisions. Different strings
do not prove different people. **Do not add study counts and call that a unique
cohort.** In particular, TCGA releases are alternate versions of overlapping
cohorts, not independent replication datasets.

By default `combined_people` is null. To report a union, supply a complete,
reviewed CSV with this exact header using `compare --crosswalk /path/map.csv`:

```csv
study_id,patient_id,person_id,source
```

Each row maps one study-scoped patient to a reviewed person identity; `source`
records the mapping's evidence (for example, a published linkage or a reviewed
curator mapping). Cover every patient in every selected study, including those
without samples. Missing, extra and duplicate study/patient keys are rejected.
The tool records the crosswalk checksum and evidence descriptions, and reports
only the number of distinct person IDs. It does **not** verify that a supplied
mapping is scientifically correct. Never generate mappings from ID equality
alone or from the assumption that different studies contain different people.

Even a valid identity mapping does not establish compatible histology,
selection, treatment timing, assay coverage or outcome definitions. The union
is a count of people in whole selected studies, not a validated pooled analysis
or a count of primary mediastinal seminomas.

### Screen selected studies for mediastinal germ-cell specimens

A broad study can include relevant specimens even when its title and description
never mention germ-cell tumors. Supply one or more public study IDs to screen
sample fields instead of searching metadata. No model credentials are needed.

```sh
python input/germ-cell/compare_cohorts.py --snapshot-dir /tmp/primary-site discover \
  --clinical-study msk_impact_50k_2026 --clinical-study gct_msk_2016 --arm 12p --review
python input/germ-cell/compare_cohorts.py --snapshot-dir /tmp/primary-site --offline discover \
  --clinical-study msk_impact_50k_2026 --clinical-study gct_msk_2016 --arm 12p --review
```

The screen follows SEM and NSGCT descendants in the captured cBioPortal cancer
type hierarchy. GCT means granular cell tumor. It requires PRIMARY_SITE equal
to Mediastinum after trimming and ignoring case, regardless of biopsy location.
Other site spellings remain separate for review. Missing required fields give
a null result. Missing codes are counted across the study.

The December 12, 2026 MSK-IMPACT 50K snapshot yielded 71 specimens from
67 patients. Eleven patients had SEM specimens and 56 had specimens in the
NSGCT family. None had both in this selection. Patients with both count once
in the total and in each relevant group. These labels cannot establish pure
seminoma. Do not add patients across studies without checking overlap.

### Verify questions 3008 through 3010

Use the two commands above with a fresh snapshot directory. The reference
uses the December 12, 2026 public API capture. Check for data changes before
scoring another release. The snapshot contains identifiers, so keep it local.

For each pair in `overlap_review`, left and right follow the listed study order.
The screen checks a selected sample against the entire other study. It reports
sample ID collisions with different patient IDs separately. Other comparisons
require both strings to match. The selected patient ID intersection also counts
patients with different samples. Missing study fields yield null counts.

In the two-study example, 21 matching pairs passed at least one screen. Of
these, 13 passed both, six passed only in 2016 (BMGCT and BYST in 50K), and
two passed only in 50K (Testis in 2016). One of those two also changed
specimen family. Flags can overlap. These differences need curator review.

Optional `--arm 12p` looks up the sample-level categorical ARMLEVEL_CNA
profile and its `12p_status` feature. It counts each selected specimen once.
Missing rows stay separate from Unchanged. A missing profile or feature
returns null counts. Multiple matching profiles, duplicate sample calls and
unexpected values stop the report. A gain cannot establish i(12p) on its own.

For question 3010, use the December 13, 2026 reference. The optional
`--review` flag also reads sample CANCER_TYPE. It reports specimens with a
mediastinal primary and the broad label Germ Cell Tumor outside the strict
screen. These remain separate from the subtype and chromosome arm counts.
A missing review field yields a null review. Older snapshots can still be
replayed without the flag.

In MSK-IMPACT 50K the broader label covers 90 specimens from 83 patient IDs.
The 19 specimens for review have 17 IDs, one shared with the strict screen.
This adds 16 patient IDs. The code breakdown is for review only.

For each pair, `sensitivity_without_site_conflicts` shows the strict counts
after temporarily setting aside specimens whose sample and patient IDs match
but whose known primary sites differ. Each study retains its other specimens.
For 50K versus MSK 2016 this leaves 10 SEM and 59 NSGCT-family specimens from
65 patient IDs. [The two records are under review](https://github.com/cBioPortal/datahub/issues/2410).
The published labels and the original counts are unchanged.
