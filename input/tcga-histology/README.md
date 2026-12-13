# Check germ-cell labels across TCGA releases

The GDC study title suggests a nonseminoma cohort. The December 12, 2026
comparison found 63 samples labeled NSGCT in GDC and SEM in PanCancer Atlas.
All 63 also linked to a GDC patient diagnosis of `Seminoma; NOS`. These are
testicular cancer studies. Refer discrepancies to curators before using the
labels to define a subtype cohort. The checker only reports aggregate counts.

Run the optional questions with
`cbioportal-mcp-qa run --questions-file input/questions-tcga-histology.yaml`.
To verify the answers without an agent, run from the repository root:

```sh
base=https://media.githubusercontent.com/media/cBioPortal/datahub/d5f07cdbc33a25089222f91c6ec07a972da783a4
dir=$(mktemp -d)
curl -fsSL "$base/crdc/gdc/nsgct_tcga_gdc/data_clinical_sample.txt" -o "$dir/gdc.tsv"
curl -fsSL "$base/crdc/gdc/nsgct_tcga_gdc/data_clinical_patient.txt" -o "$dir/patients.tsv"
curl -fsSL "$base/public/tgct_tcga_pan_can_atlas_2018/data_clinical_sample.txt" -o "$dir/atlas.tsv"
python input/tcga-histology/check_labels.py --check-reference "$dir/gdc.tsv" "$dir/patients.tsv" "$dir/atlas.tsv"
```

The checker verifies the file hashes and [expected counts](reference.json).
Omit `--check-reference` to compare later releases. Keep downloaded files
outside the repository.

Match on the participant and two-digit sample type from the TCGA sample
barcode. The GDC file adds a vial letter, which the portal omits. If removing
it makes any key ambiguous, stop for review. Join diagnosis only within GDC
and count patients with samples. Multiple specimens can belong to one person.
A broad code and its more specific descendant can legitimately differ, so the
report lists all code pairs and singles out NSGCT versus SEM for review.

See [DataHub issue #2226](https://github.com/cBioPortal/datahub/issues/2226)
for the broader question of how releases assign codes.
