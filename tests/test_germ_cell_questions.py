import importlib.util
from pathlib import Path

import pytest

from cbioportal_mcp_qa.dataset import load_questions
from cbioportal_mcp_qa.report import question_set_info

REFERENCE_DIR = Path("input/germ-cell")
QUESTIONS = Path("input/questions-germ-cell.yaml")
spec = importlib.util.spec_from_file_location("germ_cell_reference", REFERENCE_DIR / "verify_reference.py")
reference = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reference)


def test_questions_load_with_distinct_ids_and_report_metadata():
    questions = load_questions(QUESTIONS)
    assert [q.id for q in questions] == list(range(3001, 3011))
    other_ids = {
        q.id
        for path in Path("input").glob("questions*.yaml")
        if path != QUESTIONS
        for q in load_questions(path)
    }
    assert not other_ids & {q.id for q in questions}
    assert [q.study for q in questions] == ["gct_msk_2016"] * 7 + ["msk_impact_50k_2026"] * 3
    assert all(q.has_reference and q.checked for q in questions)
    info = question_set_info(str(QUESTIONS))
    assert info["title"] == "Germ-cell questions" and info["n_questions"] == 10


def test_reference_computation_keeps_site_and_histology_distinctions():
    patients = [
        {"PATIENT_ID": "a", "OVERALL_PATIENT_HISTOLOGY": "SEM"},
        {"PATIENT_ID": "b", "OVERALL_PATIENT_HISTOLOGY": "NSGCT"},
        {"PATIENT_ID": "c", "OVERALL_PATIENT_HISTOLOGY": "NSGCT"},
    ]
    samples = [
        {
            "SAMPLE_ID": "s1",
            "PATIENT_ID": "a",
            "PRIMARY_SITE": "Mediastinum",
            "METASTATIC_SITE": "NA",
            "ONCOTREE_CODE": "SEM",
        },
        {
            "SAMPLE_ID": "s2",
            "PATIENT_ID": "b",
            "PRIMARY_SITE": "Mediastinum",
            "METASTATIC_SITE": "NA",
            "ONCOTREE_CODE": "NSGCT",
        },
        {
            "SAMPLE_ID": "s3",
            "PATIENT_ID": "c",
            "PRIMARY_SITE": "Testis",
            "METASTATIC_SITE": "Mediastinum (Subcarinal LN)",
            "ONCOTREE_CODE": "SEM",
        },
    ]
    result = reference.summarize(patients, samples)
    assert result["mediastinal_primary_patients"] == 2
    assert result["mediastinal_primary_overall_histology"] == {"SEM": 1, "NSGCT": 1}
    assert result["mediastinal_metastasis_samples"] == 1
    assert result["primary_sites_of_mediastinal_metastases"] == {"Testis": 1}
    assert result["overall_patient_histology_sem"] == 1 and result["sample_oncotree_sem"] == 2
    assert result["sample_sem_with_other_overall_patient_histology"] == 1
    with pytest.raises(ValueError, match="Duplicate patient"):
        reference.summarize(patients + [patients[0]], samples)
    with pytest.raises(ValueError, match="Duplicate sample"):
        reference.summarize(patients, samples + [samples[0]])
    with pytest.raises(ValueError, match="join completely"):
        reference.summarize(patients, samples[:-1])
    with pytest.raises(ValueError, match="one sample per patient"):
        reference.summarize(patients, samples + [samples[0] | {"SAMPLE_ID": "another"}])


def test_checksum_rejects_changed_or_pointer_data(tmp_path):
    path = tmp_path / "clinical.tsv"
    path.write_text("version https://git-lfs.github.com/spec/v1\n")
    with pytest.raises(ValueError, match="checksum differs"):
        reference.read_clinical(path, reference.PATIENT_SHA256)


def test_treatment_timing_is_cross_tabulated_with_patient_resistance():
    patients, samples = [], []
    for n, (timing, resistance) in enumerate(
        [("pre", "Yes"), ("pre", "No"), ("post", "Yes"), ("", "Yes"), ("post", "")]
    ):
        pid = str(n)
        patients.append(
            {"PATIENT_ID": pid, "OVERALL_PATIENT_HISTOLOGY": "SEM", "CHEMO_RESISTANT": resistance}
        )
        samples.append(
            {
                "PATIENT_ID": pid,
                "SAMPLE_ID": "s" + pid,
                "PRIMARY_SITE": "Testis",
                "METASTATIC_SITE": "",
                "ONCOTREE_CODE": "SEM",
                "SPECIMEN_COLLECTION_PRE_OR_POST_CHEMO": timing,
            }
        )
    result = reference.summarize(patients, samples)
    assert result["timing_by_resistance"] == [
        {"timing": "Unknown", "resistance": "Yes", "patients": 1, "samples": 1},
        {"timing": "post", "resistance": "Unknown", "patients": 1, "samples": 1},
        {"timing": "post", "resistance": "Yes", "patients": 1, "samples": 1},
        {"timing": "pre", "resistance": "No", "patients": 1, "samples": 1},
        {"timing": "pre", "resistance": "Yes", "patients": 1, "samples": 1},
    ]
