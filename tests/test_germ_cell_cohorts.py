"""Snapshot integrity, cohort denominators and conservative cross-study pooling."""

import csv
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

spec = importlib.util.spec_from_file_location("germ_cell_cohorts", Path("input/germ-cell/compare_cohorts.py"))
cohorts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cohorts)


def test_discovery_is_candidate_search_not_a_claim_of_pure_seminoma():
    studies = [
        {"studyId": "mixed", "name": "Histiocytosis and Germ Cell Tumors", "publicStudy": True},
        {"studyId": "testis", "cancerTypeId": "testis", "publicStudy": True},
        {"studyId": "private", "name": "Seminoma", "publicStudy": False},
        {"studyId": "other", "name": "Breast germline study", "publicStudy": True},
    ]
    assert [s["studyId"] for s in cohorts.discover(studies)] == ["mixed", "testis"]


def test_pagination_and_offline_replay_verify_every_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(cohorts, "PAGE_SIZE", 2)
    calls = []

    class Response:
        headers = {"X-Total-Count": "3"}

        def __init__(self, data):
            self.data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return json.dumps(self.data).encode()

    def request(url, timeout):
        calls.append(url)
        page = int(parse_qs(urlparse(url).query)["pageNumber"][0])
        return Response([{"id": 1}, {"id": 2}] if page == 0 else [{"id": 3}])

    monkeypatch.setattr(cohorts, "urlopen", request)
    snapshot = cohorts.Snapshot(tmp_path)
    expected = [{"id": 1}, {"id": 2}, {"id": 3}]
    assert snapshot.rows("/studies") == expected
    assert len(calls) == 2
    monkeypatch.setattr(cohorts, "urlopen", lambda *a, **k: pytest.fail("Offline network access"))
    replay = cohorts.Snapshot(tmp_path, offline=True)
    assert replay.rows("/studies") == expected
    with pytest.raises(ValueError, match="lacks a required response"):
        replay.rows("/unrecorded")
    first = next(iter(snapshot.manifest["responses"].values()))["sha256"]
    (tmp_path / (first + ".json")).write_text("[]")
    with pytest.raises(ValueError, match="checksum differs"):
        replay.rows("/studies")


@pytest.mark.parametrize("mode", ["repeated", "truncated", "changed_total"])
def test_bad_pagination_never_returns_a_partial_cohort(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(cohorts, "PAGE_SIZE", 2)
    snapshot = cohorts.Snapshot(tmp_path)

    def page(endpoint, params):
        n = params["pageNumber"]
        if mode == "repeated":
            return [{"id": 1}, {"id": 2}], None
        if mode == "truncated":
            return [{"id": 1}], 3
        return ([{"id": 1}, {"id": 2}], 3) if n == 0 else ([{"id": 3}], 4)

    monkeypatch.setattr(snapshot, "get", page)
    with pytest.raises(ValueError, match="repeated|count differs|total changed"):
        snapshot.rows("/studies")


def fixture(study="gct"):
    patients = [{"studyId": study, "patientId": "p1"}, {"studyId": study, "patientId": "p2"}]
    samples = [
        {"studyId": study, "patientId": "p1", "sampleId": "s1"},
        {"studyId": study, "patientId": "p1", "sampleId": "s2"},
    ]
    attrs = [
        {"clinicalAttributeId": "PRIMARY_SITE", "patientAttribute": False},
        {"clinicalAttributeId": "ONCOTREE_CODE", "patientAttribute": False},
        {"clinicalAttributeId": "OVERALL_PATIENT_HISTOLOGY", "patientAttribute": True},
    ]
    pd = [
        {
            "studyId": study,
            "patientId": "p1",
            "clinicalAttributeId": "OVERALL_PATIENT_HISTOLOGY",
            "value": "NSGCT",
        }
    ]
    sd = [
        {"studyId": study, "patientId": "p1", "sampleId": sid, "clinicalAttributeId": attr, "value": value}
        for sid in ["s1", "s2"]
        for attr, value in [("PRIMARY_SITE", "Mediastinum"), ("ONCOTREE_CODE", "SEM")]
    ]
    return [
        {"studyId": study, "name": "Germ Cell", "publicStudy": True},
        patients,
        samples,
        attrs,
        pd,
        sd,
        [],
    ]


def test_multiple_specimens_and_missing_fields_do_not_inflate_patients():
    result, patients, samples = cohorts.summarize(*fixture())
    assert len(patients) == 2 and len(samples) == 2
    assert result["patients_without_samples"] == 1
    assert result["primary_mediastinal_by_overall_patient_histology"]["counts"] == {"NSGCT": 1}
    assert result["fields"]["PATIENT"]["OVERALL_PATIENT_HISTOLOGY"] == {
        "available": True,
        "denominator": 2,
        "unknown": 1,
        "counts": {"NSGCT": 1},
    }
    assert result["fields"]["PATIENT"]["CHEMO_RESISTANT"] == {"available": False, "counts": None}
    args = fixture()
    args[3] = args[3][:2]  # no overall histology in this study
    args[4] = []
    assert cohorts.summarize(*args)[0]["primary_mediastinal_by_overall_patient_histology"]["patients"] is None


@pytest.mark.parametrize(
    "mode", ["duplicate", "wrong_study", "wrong_patient", "conflict", "wrong_level", "origin_conflict"]
)
def test_inconsistent_source_data_is_rejected(mode):
    args = fixture()
    if mode == "duplicate":
        args[2].append(args[2][0])
    elif mode == "wrong_study":
        args[5][0]["studyId"] = "other"
    elif mode == "wrong_patient":
        args[5][0]["patientId"] = "p2"
    elif mode == "conflict":
        args[5].append(args[5][0] | {"value": "Testis"})
    elif mode == "wrong_level":
        args[3][0]["patientAttribute"] = True
    else:
        args[5][2]["value"] = "Testis"
    with pytest.raises(ValueError):
        cohorts.summarize(*args)


def write_crosswalk(path, rows):
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["study_id", "patient_id", "person_id", "source"])
        writer.writerows(rows)


def test_complete_reviewed_crosswalk_is_required_for_a_union(tmp_path):
    populations = {"a": {"p1", "p2"}, "b": {"p1", "p3"}}
    path = tmp_path / "crosswalk.csv"
    rows = [
        ("a", "p1", "person1", "reviewed synthetic mapping"),
        ("a", "p2", "person2", "reviewed synthetic mapping"),
        ("b", "p1", "person1", "reviewed synthetic mapping"),
        ("b", "p3", "person3", "reviewed synthetic mapping"),
    ]
    write_crosswalk(path, rows)
    result = cohorts.crosswalk_counts(path, populations)
    assert result["unique_people"] == 3
    assert result["crosswalk_sha256"] == cohorts.digest(path.read_bytes())
    for invalid in [
        rows[:-1],
        rows + [rows[0]],
        rows[:-1] + [("b", "other", "person3", "source")],
        rows[:-1] + [("b", "p3", "person3", "")],
    ]:
        write_crosswalk(path, invalid)
        with pytest.raises(ValueError):
            cohorts.crosswalk_counts(path, populations)


def test_id_collision_is_not_automatically_pooled(tmp_path):
    snapshot = cohorts.Snapshot(tmp_path)
    snapshot.path.parent.mkdir(exist_ok=True)
    snapshot.path.write_text("{}")  # fingerprint only; all endpoint responses below are synthetic
    studies = {study: fixture(study) for study in ["a", "b"]}

    def rows(endpoint, **params):
        if endpoint == "/studies":
            return [x[0] for x in studies.values()]
        _, _, study, kind = endpoint.split("/")
        n = {"patients": 1, "samples": 2, "clinical-attributes": 3, "molecular-profiles": 6}.get(kind)
        if kind == "clinical-data":
            n = 4 if params["clinicalDataType"] == "PATIENT" else 5
        return studies[study][n]

    snapshot.rows = rows
    result = cohorts.compare(snapshot, ["b", "a"])
    assert result["combined_people"] is None
    (pair,) = result["possible_overlap"]
    assert pair["shared_patient_id_strings"] == 2
    assert pair["identity_status"] == "unresolved_without_reviewed_crosswalk"
    assert "p1" not in json.dumps(result) and "s1" not in json.dumps(result)
    assert result == cohorts.compare(snapshot, ["b", "a"])
    for invalid in [["a", "a"], ["../a"], ["absent"]]:
        with pytest.raises(ValueError):
            cohorts.compare(snapshot, invalid)


def test_sample_metadata_count_must_match_captured_entities():
    args = fixture()
    args[0]["allSampleCount"] = 3
    with pytest.raises(ValueError, match="Sample count differs"):
        cohorts.summarize(*args)


@pytest.mark.parametrize("manifest", [{}, [], {"version": 1, "api": cohorts.API, "responses": []}])
def test_invalid_manifest_fails_before_network(tmp_path, monkeypatch, manifest):
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(cohorts, "urlopen", lambda *a, **k: pytest.fail("Network access"))
    with pytest.raises(ValueError, match="Unsupported snapshot"):
        cohorts.Snapshot(tmp_path, offline=True)


def test_clinical_discovery_in_a_study_without_germ_cell_metadata(tmp_path, monkeypatch, capsys):
    study = {"studyId": "broad", "name": "Pan-cancer", "publicStudy": True, "allSampleCount": 7}
    assert cohorts.discover([study]) == []
    records = [
        ("a", "SEM", "Mediastinum"),
        ("a", "SEM", "mediastinum"),
        ("a", "MGCT", "Mediastinum"),
        ("b", "child", "Mediastinum"),
        ("c", "GCT", "Mediastinum"),
        ("d", "NSGCT", "Medistinum"),
        ("e", "SEM", None),
    ]
    samples = [
        {"sampleId": f"sample-{i}", "patientId": p, "studyId": "broad"} for i, (p, _, _) in enumerate(records)
    ]
    attrs = ["ONCOTREE_CODE", "PRIMARY_SITE"]

    def rows(self, endpoint, **params):
        if endpoint == "/studies":
            return [study]
        if endpoint == "/cancer-types":
            return [
                {"cancerTypeId": "sem"},
                {"cancerTypeId": "nsgct"},
                {"cancerTypeId": "mgct", "parent": "nsgct"},
                {"cancerTypeId": "child", "parent": "mgct"},
                {"cancerTypeId": "gct", "parent": "selt"},
            ]
        if endpoint.endswith("/clinical-attributes"):
            return [{"clinicalAttributeId": name, "patientAttribute": False} for name in attrs]
        if endpoint.endswith("/samples"):
            return samples
        assert endpoint == "/studies/broad/clinical-data"
        attr = params["attributeId"]
        return [
            s | {"clinicalAttributeId": attr, "value": v}
            for s, record in zip(samples, records, strict=True)
            if (v := record[1 + attrs.index(attr)]) is not None
        ]

    monkeypatch.setattr(cohorts.Snapshot, "rows", rows)
    (tmp_path / "manifest.json").write_text(json.dumps({"version": 1, "api": cohorts.API, "responses": {}}))
    monkeypatch.setattr(
        "sys.argv", ["tool", "--snapshot-dir", str(tmp_path), "discover", "--clinical-study", "broad"]
    )
    cohorts.main()
    output = capsys.readouterr().out
    assert "sample-0" not in output
    (result,) = json.loads(output)["studies"]
    assert result["mediastinal_candidates"] == {
        "distinct_patients": 2,
        "patients_in_both": 1,
        "patients_with_sem_specimens": 1,
        "patients_with_nsgct_family_specimens": 2,
        "samples": 4,
        "samples_by_code": {"SEM": 2, "MGCT": 1, "CHILD": 1},
    }
    assert result["other_primary_sites_in_families"] == {"Medistinum": 1, "(unknown)": 1}
    assert "candidate_review" not in result
    monkeypatch.setattr(
        "sys.argv",
        ["tool", "--snapshot-dir", str(tmp_path), "discover", "--clinical-study", "broad", "--review"],
    )
    cohorts.main()
    (reviewed,) = json.loads(capsys.readouterr().out)["studies"]
    assert reviewed["candidate_review"] is None
    assert reviewed["missing_review_fields"] == ["CANCER_TYPE"]
    assert reviewed["mediastinal_candidates"] == result["mediastinal_candidates"]
    attrs.append("CANCER_TYPE")
    records[:] = [(*r, "Germ Cell Tumor" if r[1] != "GCT" else "Other") for r in records]
    cohorts.main()
    (reviewed,) = json.loads(capsys.readouterr().out)["studies"]
    assert reviewed["candidate_review"]["broad_samples"] == 4
    assert reviewed["candidate_review"]["review_samples"] == 0
    study["publicStudy"] = False
    with pytest.raises(SystemExit):
        cohorts.main()
    assert not capsys.readouterr().out


def test_missing_sample_field_is_not_a_zero_count(tmp_path, monkeypatch):
    snapshot = cohorts.Snapshot(tmp_path)
    monkeypatch.setattr(
        snapshot,
        "rows",
        lambda path: [
            {"clinicalAttributeId": "ONCOTREE_CODE", "patientAttribute": False},
            {"clinicalAttributeId": "PRIMARY_SITE", "patientAttribute": True},
        ],
    )
    result = cohorts.screen_study(snapshot, {"studyId": "mixed"}, {"SEM": "SEM"})
    assert result["mediastinal_candidates"] is None
    assert result["missing_sample_fields"] == ["PRIMARY_SITE"]


def test_discovery_requires_valid_hierarchy():
    roots = [{"cancerTypeId": "sem"}, {"cancerTypeId": "nsgct"}]
    with pytest.raises(ValueError, match="Missing"):
        cohorts.specimen_families(roots[:1])
    with pytest.raises(ValueError, match="Cycle"):
        cohorts.specimen_families(roots + [{"cancerTypeId": "x", "parent": "x"}])


def test_overlap_includes_excluded_counterparts_without_pooling():
    sem = cohorts.Specimen("private", "Mediastinum", "SEM", "SEM")
    nonsem = cohorts.Specimen("other", "mediastinum", "MGCT", "NSGCT")
    left = {"a": sem, "b": nonsem, "c": sem, "d": sem, "e": sem, "f": nonsem, "g": sem}
    right = {
        "a": sem._replace(site="Testis", code="NSGCT", family="NSGCT"),
        "b": nonsem._replace(site="Mediastinum", code="NSGCT"),
        "c": nonsem,
        "d": sem._replace(site="NA", code="", family=None),
        "e": sem._replace(code="OTHER", family=None),
        "z": sem,
    }
    result = cohorts.overlap(left, right)
    assert result["shared_selected_patient_ids"] == 2
    assert result["matching_sample_and_patient_ids"] == 4
    assert result["selected_in_both"] == 1
    assert result["selected_left_only"] == cohorts.overlap(right, left)["selected_right_only"] == 3
    assert result["different_patient_ids"] == 1
    assert result["different_primary_site"] == result["different_specimen_family"] == 1
    assert result["different_code_same_family"] == result["outside_family"] == 1
    assert result["missing_code"] == result["missing_primary_site"] == 1
    assert sum(row["samples"] for row in result["code_pairs"]) == 4
    assert "private" not in json.dumps(result)


def test_arm_results_preserve_unmeasured_samples_and_validate_joins(monkeypatch, tmp_path):
    snapshot = cohorts.Snapshot(tmp_path, offline=True)
    sem = cohorts.Specimen("p", "Mediastinum", "SEM", "SEM")
    specimens = {"a": sem, "b": sem, "c": sem._replace(site="Testis")}
    profile = {
        "studyId": "study",
        "genericAssayType": "ARMLEVEL_CNA",
        "datatype": "CATEGORICAL",
        "patientLevel": False,
        "molecularProfileId": "arm",
    }
    profiles = [profile | {"patientLevel": True}]
    monkeypatch.setattr(snapshot, "rows", lambda path: profiles)
    call = {
        "studyId": "study",
        "patientId": "p",
        "sampleId": "a",
        "molecularProfileId": "arm",
        "genericAssayStableId": "12p_status",
        "value": "Unchanged",
    }
    rows = [call, call | {"sampleId": "c"}]
    features = [{"stableId": "12q_status"}]

    def get(path, params):
        if path == "/generic-assay-meta/arm":
            return features, None
        assert path == "/generic-assay-data/arm/generic-assay/12p_status"
        assert params == {"sampleListId": "study_all"}
        return rows, len(rows)

    monkeypatch.setattr(snapshot, "get", get)

    def counts():
        return cohorts.arm_counts(snapshot, "study", specimens, "12p")["by_family"]

    assert counts() is None
    profiles.append(profile)
    assert counts() is None
    features.append({"stableId": "12p_status"})
    assert counts()["SEM"] == {"Gain": 0, "Loss": 0, "Unchanged": 1, "missing": 1}
    for change in (
        {"studyId": "x"},
        {"patientId": "x"},
        {"value": "unknown"},
        {"genericAssayStableId": "12q_status"},
        {"sampleId": "c"},
        {"molecularProfileId": "x"},
    ):
        rows[0] = call | change
        with pytest.raises(ValueError):
            counts()
    profiles.append(profile)
    with pytest.raises(ValueError, match="Ambiguous"):
        counts()


def test_broad_review_is_separate_and_deduplicates_patient_ids():
    sem = cohorts.Specimen("patient-one", "Mediastinum", "SEM", "SEM")
    extra = cohorts.Specimen("patient-two", "mediastinum", "EGCT", None)
    specimens = {
        "a": sem,
        "b": sem._replace(code="BYST", family=None),
        "c": extra,
        "d": extra._replace(code="NA"),
        "e": extra._replace(site="Testis"),
        "f": extra._replace(code="GCT"),
        "g": sem._replace(patient="patient-three"),
    }
    types = {(sid, "CANCER_TYPE"): "germ cell TUMOR" for sid in "abcde"}
    types[("f", "CANCER_TYPE")] = "Granular Cell Tumor"
    result = cohorts.review_candidates(specimens, types)
    assert result == {
        "broad_samples": 4,
        "broad_distinct_patients": 2,
        "strict_samples_outside_broad": 1,
        "review_samples": 3,
        "review_distinct_patients": 2,
        "review_patients_also_in_strict": 1,
        "additional_patient_ids": 1,
        "review_by_code": {"BYST": 1, "EGCT": 1, "(unknown)": 1},
    }
    assert "patient-" not in json.dumps(result)


def test_site_sensitivity_requires_both_ids_and_two_known_sites():
    sem = cohorts.Specimen("p", "Mediastinum", "SEM", "SEM")
    nonsem = cohorts.Specimen("q", "Mediastinum", "MGCT", "NSGCT")
    left = {"a": sem, "b": sem, "c": nonsem, "d": nonsem}
    right = {
        "a": nonsem._replace(site="Testis", patient="p"),
        "b": sem._replace(site="NA"),
        "c": nonsem._replace(site="testis", patient="unrelated"),
        "d": nonsem._replace(code="NSGCT"),
    }
    result = cohorts.overlap(left, right)
    assert result["different_primary_site"] == result["different_specimen_family"] == 1
    sensitivity = result["sensitivity_without_site_conflicts"]
    assert sensitivity["left"] == {
        "samples": 3,
        "distinct_patients": 2,
        "sem_samples": 1,
        "nsgct_family_samples": 2,
    }
    assert sensitivity["right"]["samples"] == 1
    assert sensitivity["left"] == cohorts.overlap(right, left)["sensitivity_without_site_conflicts"]["right"]
    assert all(s.selected for s in left.values())


def test_review_flag_requires_study(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["tool", "--snapshot-dir", str(tmp_path), "discover", "--review"])
    with pytest.raises(SystemExit):
        cohorts.main()
    assert "--review requires --clinical-study" in capsys.readouterr().err
