"""Discover public germ-cell studies and compare reproducible clinical snapshots.

Reports are aggregate only. A checked, complete identity crosswalk is required
before reporting a combined unique-person count across studies.
"""

import argparse
import csv
import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

API = "https://www.cbioportal.org/api"
PAGE_SIZE = 1000
STUDY_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
DISCOVERY = re.compile(r"germ[ -]*cell|seminoma|testicular|\btestis\b", re.I)
MISSING = {
    "",
    "na",
    "n/a",
    "unknown",
    "not reported",
    "[not available]",
    "[not applicable]",
    "[not reported]",
    "not available",
    "not applicable",
    "nan",
    "null",
}
FIELDS = {
    "PATIENT": [
        "OVERALL_PATIENT_HISTOLOGY",
        "CHEMO_RESISTANT",
        "OS_STATUS",
        "OS_MONTHS",
        "VITAL_STATUS",
        "FOLLOW_UP_TIME_MONTHS",
        "DFS_STATUS",
        "DFS_MONTHS",
    ],
    "SAMPLE": [
        "PRIMARY_SITE",
        "METASTATIC_SITE",
        "ONCOTREE_CODE",
        "CANCER_TYPE_DETAILED",
        "SPECIMEN_COLLECTION_PRE_OR_POST_CHEMO",
    ],
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Snapshot:
    """Append-only response capture; offline replay verifies every response hash."""

    def __init__(self, directory: Path, offline: bool = False):
        self.directory = directory
        self.offline = offline
        self.path = directory / "manifest.json"
        self.manifest = (
            json.loads(self.path.read_text())
            if self.path.exists()
            else {"version": 1, "api": API, "responses": {}}
        )
        if (
            not isinstance(self.manifest, dict)
            or self.manifest.get("version") != 1
            or self.manifest.get("api") != API
            or not isinstance(self.manifest.get("responses"), dict)
        ):
            raise ValueError("Unsupported snapshot manifest")

    def get(self, endpoint: str, params: dict | None = None) -> tuple[object, int | None]:
        url = API + endpoint + ("?" + urlencode(sorted(params.items())) if params else "")
        entry = self.manifest["responses"].get(url)
        if entry:
            sha = entry["sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", sha):
                raise ValueError("Invalid response checksum in manifest")
            raw = (self.directory / (sha + ".json")).read_bytes()
            if digest(raw) != sha:
                raise ValueError("Snapshot checksum differs; recapture into a new directory")
            return json.loads(raw), entry["total_count"]
        if self.offline:
            raise ValueError("Snapshot lacks a required response; offline mode made no request")
        with urlopen(url, timeout=60) as response:
            raw = response.read()
            total = response.headers.get("X-Total-Count")
        value = json.loads(raw)
        total = int(total) if total is not None else None
        self.directory.mkdir(parents=True, exist_ok=True)
        sha = digest(raw)
        (self.directory / (sha + ".json")).write_bytes(raw)
        self.manifest["responses"][url] = {
            "sha256": sha,
            "total_count": total,
            "fetched_at_utc": datetime.now(UTC).isoformat(),
        }
        self.path.write_text(json.dumps(self.manifest, indent=2, sort_keys=True) + "\n")
        return value, total

    def rows(self, endpoint: str, *, page_size=None, projection="DETAILED", **params) -> list[dict]:
        page_size = page_size or PAGE_SIZE
        result, seen, total = [], set(), None
        for page in range(1000):
            rows, reported_total = self.get(
                endpoint, params | {"pageSize": page_size, "pageNumber": page, "projection": projection}
            )
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise ValueError("Expected a paginated array from public API")
            if reported_total is not None:
                if total is not None and reported_total != total:
                    raise ValueError("API total changed during capture; use a new snapshot")
                total = reported_total
            fingerprint = digest(json.dumps(rows, sort_keys=True).encode())
            if rows and fingerprint in seen:
                raise ValueError("API repeated a page; refusing a potentially truncated cohort")
            seen.add(fingerprint)
            result.extend(rows)
            if len(rows) < page_size or (total is not None and len(result) >= total):
                if total is not None and len(result) != total:
                    raise ValueError("API response count differs from reported total")
                return result
        raise ValueError("API pagination limit exceeded; no partial report emitted")


def discover(studies: list[dict]) -> list[dict]:
    return [
        {k: s.get(k) for k in ("studyId", "name", "cancerTypeId", "description", "referenceGenome")}
        for s in sorted(studies, key=lambda s: s["studyId"])
        if s.get("publicStudy") is True
        and DISCOVERY.search(
            " ".join(str(s.get(k, "")) for k in ("studyId", "name", "cancerTypeId", "description"))
        )
    ]


def index(rows: list[dict], key: str) -> dict[str, dict]:
    result = {}
    for row in rows:
        value = row.get(key)
        if not isinstance(value, str) or not value or value in result:
            raise ValueError("Missing or duplicate entity identifier")
        result[value] = row
    return result


def clinical_values(rows: list[dict], key: str, entities: dict) -> dict[tuple[str, str], str]:
    values = {}
    for row in rows:
        entity, attr = row.get(key), row.get("clinicalAttributeId")
        if entity not in entities or not isinstance(attr, str):
            raise ValueError("Clinical row does not join to the captured entity list")
        pair = (entity, attr)
        value = str(row.get("value") or "").strip()
        if pair in values and values[pair] != value:
            raise ValueError("Conflicting clinical values for one entity and attribute")
        values[pair] = value
    return values


def distribution(attr: str, entities: dict, values: dict, available: set) -> dict:
    if attr not in available:
        return {"available": False, "counts": None}
    counts = Counter(values.get((entity, attr), "") for entity in entities)
    missing = sum(n for value, n in counts.items() if value.lower() in MISSING)
    if attr.endswith("_MONTHS"):
        return {"available": True, "denominator": len(entities), "unknown": missing}
    return {
        "available": True,
        "denominator": len(entities),
        "unknown": missing,
        "counts": dict(sorted((v, n) for v, n in counts.items() if v.lower() not in MISSING)),
    }


def summarize(
    metadata: dict,
    patients: list[dict],
    samples: list[dict],
    attributes: list[dict],
    patient_data: list[dict],
    sample_data: list[dict],
    profiles: list[dict],
) -> tuple[dict, set, set]:
    study = metadata["studyId"]
    if metadata.get("allSampleCount") is not None and metadata["allSampleCount"] != len(samples):
        raise ValueError("Sample count differs from study metadata; recapture into a new directory")
    p, s = index(patients, "patientId"), index(samples, "sampleId")
    if any(x.get("patientId") not in p for x in s.values()):
        raise ValueError("Sample does not join to a captured patient")
    if any(x.get("studyId") != study for x in [*patients, *samples, *patient_data, *sample_data]):
        raise ValueError("Entity or clinical data belongs to a different study")
    if any(
        x.get("patientId") != s[x["sampleId"]]["patientId"] for x in sample_data if x.get("sampleId") in s
    ):
        raise ValueError("Sample clinical row has a different patient mapping")
    pv, sv = clinical_values(patient_data, "patientId", p), clinical_values(sample_data, "sampleId", s)
    available = {"PATIENT": set(), "SAMPLE": set()}
    for a in attributes:
        available["PATIENT" if a["patientAttribute"] else "SAMPLE"].add(a["clinicalAttributeId"])
    if any(attr not in available["PATIENT"] for _, attr in pv) or any(
        attr not in available["SAMPLE"] for _, attr in sv
    ):
        raise ValueError("Clinical attribute level disagrees with metadata")
    result = {
        "study_id": study,
        "name": metadata.get("name"),
        "study_url": "https://www.cbioportal.org/study/summary?id=" + study,
        "reference_genome": metadata.get("referenceGenome"),
        "patients": len(p),
        "samples": len(s),
        "patients_without_samples": len(set(p) - {x["patientId"] for x in samples}),
        "clinical_attributes": {k: sorted(v) for k, v in available.items()},
        "fields": {"PATIENT": {}, "SAMPLE": {}},
        "molecular_profiles": [
            {k: x.get(k) for k in ("molecularProfileId", "molecularAlterationType", "datatype")}
            for x in sorted(profiles, key=lambda x: x["molecularProfileId"])
        ],
    }
    for level, fields in FIELDS.items():
        for attr in fields:
            result["fields"][level][attr] = distribution(
                attr, p if level == "PATIENT" else s, pv if level == "PATIENT" else sv, available[level]
            )
    if "PRIMARY_SITE" in available["SAMPLE"] and "OVERALL_PATIENT_HISTOLOGY" in available["PATIENT"]:
        origins = {}
        for sid, sample in s.items():
            value = sv.get((sid, "PRIMARY_SITE"), "")
            if value.lower() not in MISSING:
                origins.setdefault(sample["patientId"], set()).add(value.lower())
        if any(len(v) > 1 for v in origins.values()):
            raise ValueError("Conflicting primary sites across one patient's specimens")
        selected = {pid for pid, origin in origins.items() if "mediastinum" in origin}
        hist = Counter(pv.get((pid, "OVERALL_PATIENT_HISTOLOGY"), "") for pid in selected)
        result["primary_mediastinal_by_overall_patient_histology"] = {
            "available": True,
            "patients": len(selected),
            "counts": dict(sorted((v, n) for v, n in hist.items() if v.lower() not in MISSING)),
            "unknown_histology": sum(n for v, n in hist.items() if v.lower() in MISSING),
        }
    else:
        result["primary_mediastinal_by_overall_patient_histology"] = {
            "available": False,
            "patients": None,
            "reason": "Requires PRIMARY_SITE and OVERALL_PATIENT_HISTOLOGY at their documented levels; do not infer from study title or specimen label.",
        }
    return result, set(p), set(s)


def crosswalk_counts(path: Path, populations: dict[str, set[str]]) -> dict:
    raw = path.read_bytes()
    mapping = {}
    sources = set()
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames != ["study_id", "patient_id", "person_id", "source"]:
            raise ValueError("Crosswalk columns must be study_id,patient_id,person_id,source")
        for row in reader:
            if None in row or any(
                not isinstance(row[k], str) or not row[k].strip() for k in reader.fieldnames
            ):
                raise ValueError("Crosswalk identity and evidence fields must be nonempty")
            study, patient = row["study_id"], row["patient_id"]
            key = (study, patient)
            if study not in populations or patient not in populations[study] or key in mapping:
                raise ValueError("Crosswalk has an unknown or duplicate study/patient key")
            mapping[key] = row["person_id"].strip()
            sources.add(row["source"])
    if set(mapping) != {(study, pid) for study, patients in populations.items() for pid in patients}:
        raise ValueError("Crosswalk must cover every selected patient; no partial pooling")
    return {
        "unique_people": len(set(mapping.values())),
        "crosswalk_sha256": digest(raw),
        "evidence_sources": sorted(sources),
        "basis": "User-supplied reviewed crosswalk, not automatically established identity",
    }


def selected_studies(snapshot: Snapshot, study_ids: list[str]) -> list[dict]:
    if (
        not study_ids
        or len(set(study_ids)) != len(study_ids)
        or any(not STUDY_ID.fullmatch(s) for s in study_ids)
    ):
        raise ValueError("Provide distinct explicit study IDs")
    metadata = index(snapshot.rows("/studies"), "studyId")
    if any(metadata.get(study, {}).get("publicStudy") is not True for study in study_ids):
        raise ValueError("Study is missing or not explicitly public")
    return [metadata[study] for study in sorted(study_ids)]


def specimen_families(types: list[dict]) -> dict[str, str]:
    """Resolve descendants from the captured portal hierarchy. GCT is granular cell tumor."""
    parents = {k.upper(): (v.get("parent") or "").upper() for k, v in index(types, "cancerTypeId").items()}
    families = {"SEM": "SEM", "NSGCT": "NSGCT"}
    if not families.keys() <= parents.keys():
        raise ValueError("Missing SEM or NSGCT in the cancer type hierarchy")
    for code in parents:
        current, seen = code, set()
        while current in parents and current not in families:
            if current in seen:
                raise ValueError("Cycle in cancer type hierarchy")
            seen.add(current)
            current = parents[current]
        if current in families:
            families[code] = families[current]
    return families


def screen_study(snapshot: Snapshot, metadata: dict, families: dict[str, str]) -> dict:
    study = metadata["studyId"]
    prefix = "/studies/" + study
    attributes = snapshot.rows(prefix + "/clinical-attributes")
    available = {r["clinicalAttributeId"] for r in attributes if not r["patientAttribute"]}
    missing = sorted({"ONCOTREE_CODE", "PRIMARY_SITE"} - available)
    result = {"study_id": study, "missing_sample_fields": missing, "mediastinal_candidates": None}
    if missing:
        return result

    # Request only the two clinical fields needed for this screen, even on large pan-cancer studies.
    page = {"projection": "SUMMARY", "page_size": 20000}
    samples = index(snapshot.rows(prefix + "/samples", **page), "sampleId")
    if len(samples) != metadata["allSampleCount"]:
        raise ValueError("Sample count differs from study metadata")
    if any(r.get("studyId") != study or not r.get("patientId") for r in samples.values()):
        raise ValueError("Invalid study or patient for sample")
    fields = {}
    for attr in ("ONCOTREE_CODE", "PRIMARY_SITE"):
        rows = snapshot.rows(prefix + "/clinical-data", clinicalDataType="SAMPLE", attributeId=attr, **page)
        if any(
            r.get("studyId") != study
            or r.get("clinicalAttributeId") != attr
            or r.get("patientId") != samples.get(r.get("sampleId"), {}).get("patientId")
            for r in rows
        ):
            raise ValueError("Clinical row does not match the requested study, field or patient")
        fields[attr] = clinical_values(rows, "sampleId", samples)

    patients = {"SEM": set(), "NSGCT": set()}
    codes, other_sites = Counter(), Counter()
    unknown_codes = 0
    for sid, sample in samples.items():
        code = fields["ONCOTREE_CODE"].get((sid, "ONCOTREE_CODE"), "").upper()
        if code.lower() in MISSING:
            unknown_codes += 1
        if code not in families:
            continue
        site = fields["PRIMARY_SITE"].get((sid, "PRIMARY_SITE"), "")
        if site.casefold() != "mediastinum":
            other_sites["(unknown)" if site.lower() in MISSING else site] += 1
            continue
        codes[code] += 1
        patients[families[code]].add(sample["patientId"])
    sem, nonsem = patients["SEM"], patients["NSGCT"]
    result.update(
        study_samples=len(samples),
        samples_missing_code=unknown_codes,
        other_primary_sites_in_families=dict(other_sites),
        mediastinal_candidates={
            "samples": sum(codes.values()),
            "samples_by_code": dict(codes),
            "distinct_patients": len(sem | nonsem),
            "patients_with_sem_specimens": len(sem),
            "patients_with_nsgct_family_specimens": len(nonsem),
            "patients_in_both": len(sem & nonsem),
        },
    )
    return result


def compare(snapshot: Snapshot, study_ids: list[str], crosswalk: Path | None = None) -> dict:
    summaries, populations, sample_ids = [], {}, {}
    for metadata in selected_studies(snapshot, study_ids):
        study = metadata["studyId"]
        prefix = "/studies/" + study
        summary, patients, samples = summarize(
            metadata,
            snapshot.rows(prefix + "/patients"),
            snapshot.rows(prefix + "/samples"),
            snapshot.rows(prefix + "/clinical-attributes"),
            snapshot.rows(prefix + "/clinical-data", clinicalDataType="PATIENT"),
            snapshot.rows(prefix + "/clinical-data", clinicalDataType="SAMPLE"),
            snapshot.rows(prefix + "/molecular-profiles"),
        )
        summaries.append(summary)
        populations[study], sample_ids[study] = patients, samples
    pairs = [
        {
            "studies": [a, b],
            "shared_patient_id_strings": len(populations[a] & populations[b]),
            "shared_sample_id_strings": len(sample_ids[a] & sample_ids[b]),
            "identity_status": "unresolved_without_reviewed_crosswalk",
        }
        for a, b in combinations(sorted(populations), 2)
    ]
    pooled = crosswalk_counts(crosswalk, populations) if crosswalk else None
    return {
        "studies": summaries,
        "possible_overlap": pairs,
        "combined_people": pooled,
        "snapshot_manifest_sha256": digest(snapshot.path.read_bytes()),
        "tool_sha256": digest(Path(__file__).read_bytes()),
        "report_schema_version": 1,
        "limitations": [
            "Matching ID strings can indicate overlap or namespace collisions; different IDs do not prove different people.",
            "No combined unique-person count is reported without a complete reviewed crosswalk. A crosswalk resolves identity, not clinical compatibility.",
            "Missing clinical attributes mean unavailable, not zero patients. Specimen histology is not overall patient histology.",
            "Profiles do not establish per-gene sequencing coverage. Differences in platforms, treatment timing and selected cohorts limit comparisons.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", type=Path, required=True)
    parser.add_argument(
        "--offline", action="store_true", help="Read verified snapshot files; never request data"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    discovery = commands.add_parser("discover", help="Find metadata candidates or screen selected studies")
    discovery.add_argument(
        "--clinical-study",
        action="append",
        help="Screen primary site and specimen codes in this public study (repeatable)",
    )
    sub = commands.add_parser("compare", help="Describe explicit studies; never infer a mediastinal subtype")
    sub.add_argument("--study", action="append", required=True)
    sub.add_argument("--crosswalk", type=Path, help="Complete reviewed identity mapping; see README")
    args = parser.parse_args()
    try:
        snapshot = Snapshot(args.snapshot_dir, args.offline)
        if args.command == "discover" and args.clinical_study:
            studies = selected_studies(snapshot, args.clinical_study)
            families = specimen_families(snapshot.rows("/cancer-types"))
            result = {
                "studies": [screen_study(snapshot, study, families) for study in studies],
                "specimen_families": families,
                "primary_site": "Mediastinum",
                "limitation": "Specimen labels do not establish overall patient histology. Do not pool study counts.",
                "snapshot_manifest_sha256": digest(snapshot.path.read_bytes()),
                "tool_sha256": digest(Path(__file__).read_bytes()),
                "report_schema_version": 1,
            }
        elif args.command == "discover":
            result = {
                "candidates": discover(snapshot.rows("/studies")),
                "snapshot_manifest_sha256": digest(snapshot.path.read_bytes()),
                "tool_sha256": digest(Path(__file__).read_bytes()),
                "report_schema_version": 1,
                "limitation": "Metadata discovery is not exhaustive. Broad pan-cancer cohorts may contain germ-cell cases without naming them.",
            }
        else:
            result = compare(snapshot, args.study, args.crosswalk)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, f"No report emitted: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
