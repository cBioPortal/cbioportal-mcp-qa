"""Recompute aggregate germ-cell benchmark references from pinned DataHub files."""

import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path

PATIENT_SHA256 = "177bf0bc1a8417dcec501d1bf373c9f3f4f330a10acdc56c719b4f840b0d0e26"
SAMPLE_SHA256 = "696ed0daff81c6b39b797e4326abc746a3cd676932c21cb5b6c49d1f30922444"


def read_clinical(path: Path, expected_sha256: str) -> list[dict[str, str]]:
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256:
        raise ValueError(
            f"{path}: checksum differs from the pinned clinical file; review changes before updating references"
        )
    with path.open() as handle:
        return list(csv.DictReader((line for line in handle if not line.startswith("#")), delimiter="\t"))


def summarize(patients: list[dict[str, str]], samples: list[dict[str, str]]) -> dict:
    patient_by_id = {p["PATIENT_ID"]: p for p in patients}
    if len(patient_by_id) != len(patients):
        raise ValueError("Duplicate patient IDs")
    if len({s["SAMPLE_ID"] for s in samples}) != len(samples):
        raise ValueError("Duplicate sample IDs")
    if set(patient_by_id) != {s["PATIENT_ID"] for s in samples}:
        raise ValueError("Patient and sample IDs do not join completely")
    per_patient = Counter(s["PATIENT_ID"] for s in samples)
    if any(count != 1 for count in per_patient.values()):
        raise ValueError("This reference expects one sample per patient; review the counting method")
    mediastinal = [s for s in samples if s["PRIMARY_SITE"] == "Mediastinum"]
    metastatic = [s for s in samples if "mediastin" in s["METASTATIC_SITE"].lower()]
    timing_resistance = Counter(
        (
            s.get("SPECIMEN_COLLECTION_PRE_OR_POST_CHEMO", "").strip().lower(),
            patient_by_id[s["PATIENT_ID"]].get("CHEMO_RESISTANT", "").strip(),
        )
        for s in samples
    )
    return {
        "timing_by_resistance": [
            {
                "timing": timing or "Unknown",
                "resistance": resistance or "Unknown",
                "patients": count,
                "samples": count,
            }
            for (timing, resistance), count in sorted(timing_resistance.items())
        ],
        "study": "gct_msk_2016",
        "patients": len(patients),
        "samples": len(samples),
        "mediastinal_primary_patients": len(mediastinal),
        "mediastinal_primary_overall_histology": dict(
            sorted(
                Counter(
                    patient_by_id[s["PATIENT_ID"]]["OVERALL_PATIENT_HISTOLOGY"] for s in mediastinal
                ).items()
            )
        ),
        "mediastinal_metastasis_samples": len(metastatic),
        "primary_sites_of_mediastinal_metastases": dict(
            sorted(Counter(s["PRIMARY_SITE"] for s in metastatic).items())
        ),
        "overall_patient_histology_sem": sum(p["OVERALL_PATIENT_HISTOLOGY"] == "SEM" for p in patients),
        "sample_oncotree_sem": sum(s["ONCOTREE_CODE"] == "SEM" for s in samples),
        "sample_sem_with_other_overall_patient_histology": sum(
            s["ONCOTREE_CODE"] == "SEM"
            and patient_by_id[s["PATIENT_ID"]]["OVERALL_PATIENT_HISTOLOGY"] != "SEM"
            for s in samples
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patient_file", type=Path)
    parser.add_argument("sample_file", type=Path)
    args = parser.parse_args()
    result = summarize(
        read_clinical(args.patient_file, PATIENT_SHA256), read_clinical(args.sample_file, SAMPLE_SHA256)
    )
    expected = json.loads(Path(__file__).with_name("reference.json").read_text())
    if result != expected:
        raise ValueError(
            "Recomputed counts differ from reference.json; investigate before changing the benchmark"
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
