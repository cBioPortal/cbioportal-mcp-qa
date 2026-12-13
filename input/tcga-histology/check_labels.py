"""Compare the published TCGA germ-cell releases without reassigning histology."""

import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import Path

# DataHub d5f07cdbc33a25089222f91c6ec07a972da783a4, in CLI argument order.
SHA256 = (
    "f3a490bf2780e292c2ce0be4152de192b8a365cd26e5d0de6a0d9a882bd96b0f",
    "d4c7bf4a373419d160abad9af95733a3a5e8be22439b29fc5f8f37786e1197e5",
    "a1f9831e0806ddf4672928037c215032b6ac6461ff34fd445c2e4c9ce387627a",
)
BARCODE = re.compile(r"(TCGA-[A-Z0-9]{2}-[A-Z0-9]{4})-([0-9]{2})[A-Z]?")


def read_rows(path: Path, expected: str | None):
    raw = path.read_bytes()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("File differs from the pinned reference. Check the release and Git LFS download.")
    lines = io.StringIO(raw.decode("utf-8-sig"))
    return list(csv.DictReader((line for line in lines if not line.startswith("#")), delimiter="\t"))


def sample_index(rows):
    samples = {}
    for row in rows:
        match = BARCODE.fullmatch(row["SAMPLE_ID"])
        if not match or match[1] != row["PATIENT_ID"]:
            raise ValueError("Invalid TCGA barcode or patient mismatch")
        key = (match[1], match[2])
        if key in samples:
            raise ValueError("Ambiguous TCGA sample barcode after removing vial suffix")
        samples[key] = (row["ONCOTREE_CODE"] or "").strip().upper()
    return samples


def compare(gdc_rows, patient_rows, atlas_rows):
    gdc, atlas = sample_index(gdc_rows), sample_index(atlas_rows)
    diagnoses = {}
    for row in patient_rows:
        patient = row["PATIENT_ID"]
        if not patient or patient in diagnoses:
            raise ValueError("Missing or duplicate patient ID")
        diagnoses[patient] = (row["PRIMARY_DIAGNOSIS"] or "").strip()
    patients = {patient for patient, _ in gdc}
    if not patients <= diagnoses.keys():
        raise ValueError("Sample has no matching GDC patient")
    shared = gdc.keys() & atlas.keys()
    if not shared:
        raise ValueError("No shared TCGA samples")
    pairs = Counter((gdc[k], atlas[k]) for k in shared if gdc[k] and atlas[k])
    flagged = [k for k in shared if gdc[k] == "NSGCT" and atlas[k] == "SEM"]
    return {
        "gdc_samples": len(gdc),
        "gdc_codes": dict(Counter(gdc.values())),
        "gdc_sampled_patients": len(patients),
        "sampled_patients_with_diagnosis": sum(bool(diagnoses[p]) for p in patients),
        "shared_samples": len(shared),
        "only_gdc": len(gdc) - len(shared),
        "only_atlas": len(atlas) - len(shared),
        "shared_missing_code": len(shared) - sum(pairs.values()),
        "code_pairs": [{"gdc": g, "atlas": a, "samples": n} for (g, a), n in sorted(pairs.items())],
        "gdc_nsgct_atlas_sem_samples": len(flagged),
        "of_these_with_gdc_seminoma_nos": sum(diagnoses[p] == "Seminoma; NOS" for p, _ in flagged),
        "interpretation": "Review differences with curators. Neither release establishes a corrected diagnosis.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("gdc_samples", "gdc_patients", "atlas_samples"):
        parser.add_argument(name, type=Path)
    parser.add_argument(
        "--check-reference", action="store_true", help="Require the pinned data files and counts"
    )
    args = parser.parse_args()
    paths = args.gdc_samples, args.gdc_patients, args.atlas_samples
    try:
        result = compare(
            *(
                read_rows(p, sha if args.check_reference else None)
                for p, sha in zip(paths, SHA256, strict=True)
            )
        )
        if args.check_reference and result != json.loads(
            Path(__file__).with_name("reference.json").read_text()
        ):
            raise ValueError("Counts differ from the benchmark reference")
    except (OSError, ValueError, KeyError, csv.Error) as exc:
        parser.exit(2, f"Cannot compare clinical files: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
