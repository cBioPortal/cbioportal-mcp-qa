# Germ-cell reference questions

`input/questions-germ-cell.yaml` is a separately runnable four-question set. It checks primary mediastinal seminoma retrieval, primary versus metastatic site, patient versus specimen histology, and the limits of a four-patient subgroup. It does not change the main benchmark.

```sh
uv run cbioportal-mcp-qa run --questions-file input/questions-germ-cell.yaml --questions 3001-3004
```

That command calls the configured agent and consumes its account's credits. The question references were checked against public clinical files on **2026-12-05**; no deployed-agent results are included or claimed here. Check the live deployment's data before publishing benchmark scores against these fixed references.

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
