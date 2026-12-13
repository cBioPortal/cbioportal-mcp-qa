import importlib.util
import json
from pathlib import Path

import pytest

from cbioportal_mcp_qa.dataset import load_questions

DIRECTORY = Path("input/tcga-histology")
spec = importlib.util.spec_from_file_location("check_labels", DIRECTORY / "check_labels.py")
labels = importlib.util.module_from_spec(spec)
spec.loader.exec_module(labels)


def sample(suffix, code):
    return {"PATIENT_ID": "TCGA-XY-0001", "SAMPLE_ID": "TCGA-XY-0001-" + suffix, "ONCOTREE_CODE": code}


def test_barcode_join_preserves_specimens_and_does_not_count_missing_labels_as_conflicts():
    patients = [
        {"PATIENT_ID": "TCGA-XY-0001", "PRIMARY_DIAGNOSIS": "Seminoma; NOS"},
        {"PATIENT_ID": "TCGA-XY-0002", "PRIMARY_DIAGNOSIS": "Seminoma; NOS"},
    ]
    result = labels.compare(
        [sample("01A", "NSGCT"), sample("05A", "NSGCT"), sample("06A", "NSGCT")],
        patients,
        [sample("05", ""), sample("01", "SEM"), sample("02", "SEM")],
    )
    assert result["shared_samples"] == 2
    assert result["only_gdc"] == result["only_atlas"] == 1
    assert result["shared_missing_code"] == 1
    assert result["gdc_nsgct_atlas_sem_samples"] == result["of_these_with_gdc_seminoma_nos"] == 1
    assert result["gdc_sampled_patients"] == 1
    assert "TCGA-XY" not in json.dumps(result)


def test_rejects_ambiguous_vials_and_invalid_patient_links():
    with pytest.raises(ValueError, match="Ambiguous"):
        labels.sample_index([sample("01A", "SEM"), sample("01B", "SEM")])
    with pytest.raises(ValueError, match="mismatch"):
        labels.sample_index([sample("01", "SEM") | {"PATIENT_ID": "TCGA-XY-0002"}])
    with pytest.raises(ValueError, match="no matching"):
        labels.compare([sample("01A", "NSGCT")], [], [sample("01", "SEM")])


def test_reference_check_rejects_lfs_pointer(tmp_path):
    path = tmp_path / "pointer"
    path.write_text("version https://git-lfs.github.com/spec/v1")
    with pytest.raises(ValueError, match="pinned"):
        labels.read_rows(path, labels.SHA256[0])


def test_questions_match_reference_and_have_unique_ids():
    path = Path("input/questions-tcga-histology.yaml")
    questions = load_questions(path)
    reference = json.loads((DIRECTORY / "reference.json").read_text())
    other = {q.id for f in Path("input").glob("questions*.yaml") if f != path for q in load_questions(f)}
    assert len(questions) == 2
    for question in questions:
        assert question.id not in other and question.checked and question.has_reference
        assert str(reference["shared_samples"]) in question.expected_answer
        assert str(reference["gdc_nsgct_atlas_sem_samples"]) in question.expected_answer
