#!/usr/bin/env python3
"""Download and prepare EPA/USGS Escherichia coli water-quality data.

This program uses only the Python standard library. It retrieves current WQX 3.0
Water Quality Portal records in resumable state-year chunks, keeps every raw CSV,
and produces analysis-ready result, activity, site-day, and site tables.

Primary source:
  https://www.waterqualitydata.us/wqx3/Result/search

Completeness check for the USGS portion:
  https://api.waterdata.usgs.gov/samples-data/results/count

The code intentionally does not label unsampled locations as negatives. It creates
observed detection/nondetection labels only when the submitted result metadata is
sufficiently determinate.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, MutableMapping, Optional, Sequence

VERSION = "1.1.1"
USER_AGENT = f"epa-usgs-ecoli-extractor/{VERSION} (research data acquisition)"
WQP_RESULT_BASE = "https://www.waterqualitydata.us/wqx3/Result/search"
WQP_STATION_BASE = "https://www.waterqualitydata.us/wqx3/Station/search"
USGS_SAMPLES_BASE = "https://api.waterdata.usgs.gov/samples-data"

STATE_FIPS: dict[str, str] = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06",
    "CO": "08", "CT": "09", "DE": "10", "DC": "11", "FL": "12",
    "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18",
    "IA": "19", "KS": "20", "KY": "21", "LA": "22", "ME": "23",
    "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28",
    "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
    "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38",
    "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44",
    "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49",
    "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55",
    "WY": "56", "AS": "60", "GU": "66", "MP": "69", "PR": "72",
    "VI": "78",
}
FIPS_STATE = {v: k for k, v in STATE_FIPS.items()}

DEFAULT_CONFIG: dict[str, Any] = {
    "output_dir": "output_leafy_greens_poc",
    "start_date": "2010-01-01",
    "end_date": "2026-08-26",
    "states": ["CA", "AZ", "CO", "TX"],
    "characteristic_name": "Escherichia coli",
    "sample_media": "Water",
    "providers": ["NWIS", "STORET"],
    "data_profile": "fullPhysChem",
    "chunk_years": 1,
    "download_station_metadata": True,
    "verify_usgs_counts": True,
    "download_usgs_direct_results": False,
    "timeout_seconds": 300,
    "max_retries": 5,
    "backoff_initial_seconds": 2.0,
    "sleep_between_requests_seconds": 0.4,
    "overwrite": False,
    "usgs_api_key_environment_variables": ["USGS_API_KEY", "API_USGS_PAT"],
    "synthetic_demo": False,
}

# Canonical field aliases. Header comparison ignores punctuation, spaces, slashes,
# and capitalization, so both WQX 3.0 and legacy-style names can be recognized.
ALIASES: dict[str, list[str]] = {
    "provider": ["ProviderName", "Provider", "DataSourceName", "SourceProvider"],
    "organization_id": ["Org_Identifier", "Organization_Identifier", "OrganizationIdentifier", "OrganizationID"],
    "organization_name": ["Org_FormalName", "Organization_FormalName", "OrganizationFormalName", "OrganizationName"],
    "project_id": ["Project_Identifier", "ProjectIdentifier", "ProjectID"],
    "project_name": ["Project_Name", "ProjectName"],
    "activity_id": ["Activity_ActivityIdentifier", "Activity_Identifier", "ActivityIdentifier", "ActivityID"],
    "activity_type": ["Activity_TypeCode", "ActivityTypeCode", "Activity_TypeName", "ActivityTypeName"],
    "activity_media": ["Activity_Media", "Activity_MediaName", "ActivityMediaName", "SampleMedia"],
    "activity_media_subdivision": ["Activity_MediaSubdivisionName", "ActivityMediaSubdivisionName"],
    "activity_start_date": ["Activity_StartDate", "ActivityStartDate", "Activity_StartDateTime"],
    "activity_start_time": ["Activity_StartTime", "ActivityStartTime", "ActivityStartTime/Time", "Activity_StartTime_Time"],
    "activity_start_timezone": ["Activity_StartTimeZone", "ActivityStartTimeZone", "ActivityStartTime/TimeZoneCode", "Activity_StartTime_TimeZoneCode"],
    "activity_comment": ["Activity_Comment", "Activity_CommentText", "ActivityCommentText", "ActivityComment"],
    "activity_depth_value": ["Activity_DepthHeightMeasure", "ActivityDepthHeightMeasure/MeasureValue", "ActivityDepthHeightMeasureValue"],
    "activity_depth_unit": ["Activity_DepthHeightMeasureUnit", "ActivityDepthHeightMeasure/MeasureUnitCode", "ActivityDepthHeightMeasureUnitCode"],
    "sample_collection_method_id": ["SampleCollectionMethod_Identifier", "SampleCollectionMethodIdentifier", "SampleCollectionMethod/MethodIdentifier"],
    "sample_collection_method_name": ["SampleCollectionMethod_Name", "SampleCollectionMethodName", "SampleCollectionMethod/MethodName"],
    "monitoring_location_id": ["Location_Identifier", "MonitoringLocation_Identifier", "MonitoringLocationIdentifier", "LocationIdentifier"],
    "monitoring_location_name": ["Location_Name", "MonitoringLocation_Name", "MonitoringLocationName", "LocationName"],
    "site_type": ["Location_Type", "Location_TypeName", "MonitoringLocation_TypeName", "MonitoringLocationTypeName", "SiteTypeName"],
    "latitude": ["Location_Latitude", "Location_LatitudeMeasure", "LatitudeMeasure", "MonitoringLocation_Latitude", "Latitude"],
    "longitude": ["Location_Longitude", "Location_LongitudeMeasure", "LongitudeMeasure", "MonitoringLocation_Longitude", "Longitude"],
    "horizontal_datum": ["Location_HorizontalCoordinateReferenceSystemDatumName", "HorizontalCoordinateReferenceSystemDatumName", "HorizontalDatumName"],
    "horizontal_accuracy_value": ["Location_HorizontalAccuracyMeasure", "HorizontalAccuracyMeasure/MeasureValue", "HorizontalAccuracyMeasureValue"],
    "horizontal_accuracy_unit": ["Location_HorizontalAccuracyMeasureUnit", "HorizontalAccuracyMeasure/MeasureUnitCode", "HorizontalAccuracyMeasureUnitCode"],
    "horizontal_collection_method": ["Location_HorizontalCollectionMethodName", "HorizontalCollectionMethodName"],
    "state_code": ["Location_State", "Location_StateCode", "StateCode", "StateCodeText", "StateFips", "StateFIPS"],
    "county_code": ["Location_County", "Location_CountyCode", "CountyCode", "CountyFips", "CountyFIPS"],
    "country_code": ["Location_Country", "Location_CountryCode", "CountryCode", "CountryFips", "CountryFIPS"],
    "hydrologic_unit": ["Location_HUCEightDigitCode", "Location_HydrologicUnitCode", "HydrologicUnitCode", "HUCEightDigitCode", "HUC8"],
    "result_id": ["Result_MeasureIdentifier", "Result_Identifier", "ResultIdentifier", "ResultID", "Record_IdentifierUserSupplied", "RecordIdentifierUserSupplied"],
    "result_status": ["Result_MeasureStatusIdentifier", "Result_StatusIdentifier", "ResultStatusIdentifier", "ResultStatus"],
    "result_value_type": ["Result_MeasureValueType", "Result_MeasureType", "Result_ValueTypeName", "ResultValueTypeName", "ResultMeasureType"],
    "result_detection_condition": ["Result_ResultDetectionCondition", "Result_DetectionCondition", "Result_DetectionConditionText", "ResultDetectionConditionText", "DetectionCondition"],
    "characteristic": ["Result_Characteristic", "Result_CharacteristicName", "CharacteristicName", "Characteristic"],
    "characteristic_user_supplied": ["Result_CharacteristicUserSupplied", "CharacteristicUserSupplied", "ObservedProperty"],
    "subject_taxon": ["Result_SubjectTaxonomicName", "SubjectTaxonomicName", "TaxonName"],
    "usgs_pcode": ["USGSpcode", "Result_USGSPCode", "USGSPCode", "USGSParameterCode", "ParameterCode"],
    "result_measure": ["Result_Measure", "Result_MeasureValue", "ResultMeasureValue", "MeasureValue", "ResultValue"],
    "result_unit": ["Result_MeasureUnit", "Result_MeasureUnitCode", "MeasureUnitCode", "ResultMeasureUnit", "ResultUnit"],
    "sample_fraction": ["Result_SampleFraction", "Result_SampleFractionText", "ResultSampleFractionText", "SampleFraction"],
    "analytical_method_id": ["ResultAnalyticalMethod_Identifier", "Result_AnalyticalMethod_Identifier", "ResultAnalyticalMethodIdentifier", "ResultAnalyticalMethod/MethodIdentifier", "MethodIdentifier"],
    "analytical_method_context": ["ResultAnalyticalMethod_IdentifierContext", "Result_AnalyticalMethod_Context", "ResultAnalyticalMethodContext", "ResultAnalyticalMethod/MethodIdentifierContext", "MethodIdentifierContext"],
    "analytical_method_name": ["ResultAnalyticalMethod_Name", "Result_AnalyticalMethod_Name", "ResultAnalyticalMethodName", "ResultAnalyticalMethod/MethodName", "MethodName"],
    "laboratory_name": ["LabInfo_LaboratoryName", "LabInfo_LabName", "Result_LaboratoryName", "LaboratoryName", "LabName"],
    "result_comment": ["DataQuality_ResultComment", "Result_CommentText", "ResultCommentText", "ResultComment"],
    "laboratory_comment": ["LabInfo_LaboratoryComment", "Result_LaboratoryCommentText", "ResultLabCommentText", "LaboratoryCommentText"],
    "result_qualifier": ["Result_MeasureQualifierCode", "Result_ResultQualifierIdentifier", "ResultQualifierIdentifier", "ResultQualifier", "QualifierCode"],
    "detection_limit_type": ["DetectionLimit_TypeA", "DetectionLimit_TypeName", "DetectionQuantitationLimitTypeName", "Result_DetectionQuantitationLimitTypeName"],
    "detection_limit_value": ["DetectionLimit_MeasureA", "DetectionLimit_Measure", "DetectionLimit_MeasureValue", "DetectionQuantitationLimitMeasure/MeasureValue", "DetectionQuantitationLimitMeasureValue"],
    "detection_limit_unit": ["DetectionLimit_MeasureUnitA", "DetectionLimit_MeasureUnit", "DetectionLimit_MeasureUnitCode", "DetectionQuantitationLimitMeasure/MeasureUnitCode", "DetectionQuantitationLimitMeasureUnitCode"],
    "detection_limit_comment": ["DetectionLimit_CommentA", "DetectionLimit_Comment", "DetectionQuantitationLimitCommentText"],
    "detection_limit_type_b": ["DetectionLimit_TypeB"],
    "detection_limit_value_b": ["DetectionLimit_MeasureB"],
    "detection_limit_unit_b": ["DetectionLimit_MeasureUnitB"],
    "detection_limit_comment_b": ["DetectionLimit_CommentB"],
    "statistical_base": ["Result_StatisticalBase", "Result_StatisticalBaseCode", "ResultStatisticalBaseCode", "StatisticalBaseCode"],
    "time_basis": ["Result_TimeBasis", "Result_TimeBasisText", "ResultTimeBasisText", "TimeBasisText"],
    "weight_basis": ["Result_WeightBasisText", "ResultWeightBasisText", "WeightBasisText"],
    "temperature_basis": ["Result_MeasureTemperatureBasis", "Result_TemperatureBasisText", "ResultTemperatureBasisText", "TemperatureBasisText"],
}

RESULT_COLUMNS: list[str] = [
    "observation_key", "source_system", "provider", "organization_id", "organization_name",
    "project_id", "project_name", "monitoring_location_id", "monitoring_location_name",
    "site_type", "waterbody_class", "is_surface_water_candidate", "is_agricultural_water_candidate",
    "latitude", "longitude", "coordinate_valid", "coordinate_scope", "horizontal_datum",
    "horizontal_accuracy_value", "horizontal_accuracy_unit", "horizontal_collection_method",
    "state_code", "county_code", "country_code", "hydrologic_unit",
    "activity_id", "activity_key", "activity_type", "activity_media", "activity_media_subdivision",
    "sample_date", "sample_time", "sample_timezone", "sample_datetime_text", "temporal_precision",
    "date_valid", "activity_depth_value", "activity_depth_unit", "sample_collection_method_id",
    "sample_collection_method_name", "activity_comment",
    "result_id", "result_status", "result_value_type", "characteristic", "characteristic_user_supplied",
    "subject_taxon", "usgs_pcode", "result_detection_condition", "result_value_raw",
    "result_value_numeric", "result_qualifier", "label_detected", "label_rule",
    "is_censored", "censor_direction", "enumeration_basis", "unit_raw", "value_per_100ml",
    "unit_normalization_status", "measurement_class", "sample_fraction", "analytical_method_id",
    "analytical_method_context", "analytical_method_name", "method_family", "laboratory_name",
    "detection_limit_type", "detection_limit_value", "detection_limit_unit",
    "detection_limit_per_100ml", "detection_limit_normalization_status", "detection_limit_comment",
    "n_detection_limits", "detection_limits_json", "result_comment",
    "laboratory_comment", "statistical_base", "time_basis", "weight_basis", "temperature_basis",
    "is_quality_control_sample", "is_duplicate_sample", "is_statistical_summary",
    "is_invalid_result_status", "is_individual_sample_result", "include_primary_detection", "include_primary_quantitative",
    "exclusion_reasons", "query_state", "query_start_date", "query_end_date", "raw_files",
    "raw_first_row_number", "duplicate_count", "label_conflict", "value_conflict",
]

DL_PRIORITY = {
    "method detection level": 1,
    "method detection limit": 1,
    "lower quantitation limit": 2,
    "reporting limit": 3,
    "estimated detection level": 4,
    "detection limit": 5,
    "": 99,
}


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def clean_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"na", "n/a", "null", "none", "nan"}:
        return None
    return text


def parse_float(value: Any) -> Optional[float]:
    text = clean_text(value)
    if text is None:
        return None
    text = text.replace(",", "")
    match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        result = float(match.group(0))
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def parse_date(value: Any) -> Optional[str]:
    text = clean_text(value)
    if text is None:
        return None
    # Activity_StartDateTime can occur in narrow profiles.
    token = text[:10]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(token, fmt).date().isoformat()
        except ValueError:
            pass
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def parse_iso_date(value: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except Exception as exc:
        raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}") from exc


def to_wqp_date(value: str) -> str:
    return dt.date.fromisoformat(value).strftime("%m-%d-%Y")


def date_chunks(start: dt.date, end: dt.date, years_per_chunk: int) -> Iterator[tuple[dt.date, dt.date]]:
    if years_per_chunk < 1:
        raise ValueError("chunk_years must be at least 1")
    cursor = start
    while cursor <= end:
        target_year = min(cursor.year + years_per_chunk - 1, end.year)
        chunk_end = dt.date(target_year, 12, 31)
        if chunk_end > end:
            chunk_end = end
        yield cursor, chunk_end
        cursor = chunk_end + dt.timedelta(days=1)


def safe_relpath(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def resolve_output_dir(config_path: Path, config: Mapping[str, Any]) -> Path:
    raw = Path(str(config["output_dir"]))
    if raw.is_absolute():
        return raw
    return (config_path.parent / raw).resolve()


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        user = json.load(fh)
    config = dict(DEFAULT_CONFIG)
    config.update(user)
    config["states"] = normalize_states(config.get("states", []))
    start = parse_iso_date(str(config["start_date"]), "start_date")
    end = parse_iso_date(str(config["end_date"]), "end_date")
    if end < start:
        raise ValueError("end_date must not precede start_date")
    if not config["states"]:
        raise ValueError("At least one state is required")
    providers = [str(x).upper() for x in config.get("providers", [])]
    invalid_providers = sorted(set(providers) - {"NWIS", "STORET"})
    if invalid_providers:
        raise ValueError(f"Unsupported WQP providers: {invalid_providers}")
    config["providers"] = providers
    config["chunk_years"] = int(config["chunk_years"])
    config["timeout_seconds"] = int(config["timeout_seconds"])
    config["max_retries"] = int(config["max_retries"])
    config["backoff_initial_seconds"] = float(config["backoff_initial_seconds"])
    config["sleep_between_requests_seconds"] = float(config["sleep_between_requests_seconds"])
    return config


def normalize_states(states: Any) -> list[str]:
    if isinstance(states, str):
        states = [x.strip() for x in states.split(",") if x.strip()]
    normalized = [str(x).strip().upper() for x in states]
    if normalized == ["ALL"] or "ALL" in normalized:
        return sorted(STATE_FIPS)
    invalid = [x for x in normalized if x not in STATE_FIPS]
    if invalid:
        raise ValueError(f"Unknown postal state/territory codes: {invalid}")
    return sorted(dict.fromkeys(normalized))


def build_url(base: str, params: Sequence[tuple[str, Any]]) -> str:
    clean_params: list[tuple[str, str]] = []
    for key, value in params:
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        clean_params.append((key, str(value)))
    return base + "?" + urllib.parse.urlencode(clean_params, doseq=True, safe=",")


def request_id(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]


def wqp_result_url(config: Mapping[str, Any], state: str, start: str, end: str) -> str:
    params: list[tuple[str, Any]] = [
        ("statecode", f"US:{STATE_FIPS[state]}"),
        ("sampleMedia", config["sample_media"]),
        ("characteristicName", config["characteristic_name"]),
        ("startDateLo", to_wqp_date(start)),
        ("startDateHi", to_wqp_date(end)),
        ("mimeType", "csv"),
        ("dataProfile", config["data_profile"]),
    ]
    params.extend(("providers", p) for p in config["providers"])
    return build_url(WQP_RESULT_BASE, params)


def wqp_station_url(config: Mapping[str, Any], state: str, start: str, end: str) -> str:
    params: list[tuple[str, Any]] = [
        ("statecode", f"US:{STATE_FIPS[state]}"),
        ("sampleMedia", config["sample_media"]),
        ("characteristicName", config["characteristic_name"]),
        ("startDateLo", to_wqp_date(start)),
        ("startDateHi", to_wqp_date(end)),
        ("mimeType", "csv"),
    ]
    params.extend(("providers", p) for p in config["providers"])
    return build_url(WQP_STATION_BASE, params)


def usgs_count_url(config: Mapping[str, Any], state: str, start: str, end: str) -> str:
    params = [
        ("mimeType", "text/csv"),
        ("activityMediaName", config["sample_media"]),
        ("stateFips", f"US:{STATE_FIPS[state]}"),
        ("characteristic", config["characteristic_name"]),
        ("activityStartDateLower", start),
        ("activityStartDateUpper", end),
    ]
    return build_url(f"{USGS_SAMPLES_BASE}/results/count", params)


def usgs_result_url(config: Mapping[str, Any], state: str, start: str, end: str) -> str:
    params = [
        ("mimeType", "text/csv"),
        ("activityMediaName", config["sample_media"]),
        ("stateFips", f"US:{STATE_FIPS[state]}"),
        ("characteristic", config["characteristic_name"]),
        ("activityStartDateLower", start),
        ("activityStartDateUpper", end),
    ]
    return build_url(f"{USGS_SAMPLES_BASE}/results/{str(config['data_profile']).lower()}", params)


def load_manifest(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def write_manifest(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = [
        "request_id", "source", "record_type", "state", "state_fips",
        "start_date", "end_date", "url", "local_path", "status",
        "http_status", "content_type", "bytes", "sha256", "row_count",
        "wqp_request_id", "fetched_at_utc", "error",
    ]
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({col: row.get(col, "") for col in columns})
    temp.replace(path)


def plan_requests(config_path: Path, config: Mapping[str, Any]) -> Path:
    output_dir = resolve_output_dir(config_path, config)
    manifest_path = output_dir / "manifests" / "query_manifest.csv"
    old = {r["request_id"]: r for r in load_manifest(manifest_path) if r.get("request_id")}
    start = parse_iso_date(str(config["start_date"]), "start_date")
    end = parse_iso_date(str(config["end_date"]), "end_date")
    planned: list[dict[str, Any]] = []

    for state in config["states"]:
        for chunk_start, chunk_end in date_chunks(start, end, int(config["chunk_years"])):
            s = chunk_start.isoformat()
            e = chunk_end.isoformat()
            requests: list[tuple[str, str, str, Path]] = []
            result_url = wqp_result_url(config, state, s, e)
            result_path = output_dir / "raw" / "wqp_wqx3" / "results" / state / f"{s}_{e}.csv"
            requests.append(("wqp_wqx3", "result", result_url, result_path))

            if config.get("download_station_metadata", True):
                station_url = wqp_station_url(config, state, s, e)
                station_path = output_dir / "raw" / "wqp_wqx3" / "stations" / state / f"{s}_{e}.csv"
                requests.append(("wqp_wqx3", "station", station_url, station_path))

            if config.get("verify_usgs_counts", True):
                count_url = usgs_count_url(config, state, s, e)
                count_path = output_dir / "raw" / "usgs_samples" / "counts" / state / f"{s}_{e}.csv"
                requests.append(("usgs_samples", "count", count_url, count_path))

            if config.get("download_usgs_direct_results", False):
                direct_url = usgs_result_url(config, state, s, e)
                direct_path = output_dir / "raw" / "usgs_samples" / "results" / state / f"{s}_{e}.csv"
                requests.append(("usgs_samples", "result_direct", direct_url, direct_path))

            for source, record_type, url, local_path in requests:
                rid = request_id(url)
                prior = old.get(rid, {})
                row = {
                    "request_id": rid,
                    "source": source,
                    "record_type": record_type,
                    "state": state,
                    "state_fips": STATE_FIPS[state],
                    "start_date": s,
                    "end_date": e,
                    "url": url,
                    "local_path": safe_relpath(local_path, output_dir),
                    "status": prior.get("status", "planned"),
                    "http_status": prior.get("http_status", ""),
                    "content_type": prior.get("content_type", ""),
                    "bytes": prior.get("bytes", ""),
                    "sha256": prior.get("sha256", ""),
                    "row_count": prior.get("row_count", ""),
                    "wqp_request_id": prior.get("wqp_request_id", ""),
                    "fetched_at_utc": prior.get("fetched_at_utc", ""),
                    "error": prior.get("error", ""),
                }
                # Do not trust a historical success if the file disappeared.
                if row["status"] == "success" and not local_path.exists():
                    row["status"] = "planned"
                    row["error"] = "Manifest said success but local file was missing."
                planned.append(row)

    write_manifest(manifest_path, planned)
    write_query_summary(output_dir, planned, config)
    print(f"Planned {len(planned)} requests in {manifest_path}")
    return manifest_path


def write_query_summary(output_dir: Path, rows: Sequence[Mapping[str, Any]], config: Mapping[str, Any]) -> None:
    summary = {
        "created_at_utc": utc_now(),
        "extractor_version": VERSION,
        "characteristic_name": config["characteristic_name"],
        "sample_media": config["sample_media"],
        "states": config["states"],
        "start_date": config["start_date"],
        "end_date": config["end_date"],
        "providers": config["providers"],
        "number_of_requests": len(rows),
        "synthetic_demo": bool(config.get("synthetic_demo", False)),
        "requests_by_type": {
            f"{source}.{record_type}": n
            for (source, record_type), n in sorted(
                Counter((r["source"], r["record_type"]) for r in rows).items()
            )
        },
    }
    path = output_dir / "manifests" / "query_summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)


def get_usgs_api_key(config: Mapping[str, Any]) -> Optional[str]:
    for env_name in config.get("usgs_api_key_environment_variables", []):
        value = os.environ.get(str(env_name))
        if value:
            return value.strip()
    return None


def sha256_file(path: Path, block_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(block_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def response_headers_dict(headers: Any) -> dict[str, str]:
    try:
        return {str(k): str(v) for k, v in headers.items()}
    except Exception:
        return {}


def validate_csv(path: Path, record_type: str) -> tuple[int, list[str]]:
    with path.open("rb") as fh:
        prefix = fh.read(4096)
    lowered = prefix.lstrip().lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        raise ValueError("Response was HTML rather than CSV")
    if lowered.startswith(b"{") and b"error" in lowered[:1000]:
        raise ValueError("Response appears to be a JSON error rather than CSV")
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if header is None:
                raise ValueError("CSV response was empty")
            normalized = {normalize_header(x) for x in header}
            if record_type in {"result", "result_direct"}:
                indicators = {"resultmeasure", "resultmeasurevalue", "resultidentifier", "activityidentifier", "locationidentifier", "monitoringlocationidentifier"}
                if not (normalized & indicators):
                    raise ValueError(f"CSV header does not look like a result profile: {header[:12]}")
            elif record_type == "station":
                indicators = {"locationidentifier", "monitoringlocationidentifier", "locationlatitude", "monitoringlocationlatitude", "latitude", "latitudemeasure"}
                if not (normalized & indicators):
                    raise ValueError(f"CSV header does not look like a station profile: {header[:12]}")
            row_count = sum(1 for _ in reader)
            return row_count, header
    except csv.Error as exc:
        raise ValueError(f"Could not parse CSV: {exc}") from exc


def download_one(row: MutableMapping[str, Any], output_dir: Path, config: Mapping[str, Any]) -> None:
    target = output_dir / str(row["local_path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    overwrite = bool(config.get("overwrite", False))
    if target.exists() and row.get("status") == "success" and not overwrite:
        # Revalidate to catch truncated local files.
        try:
            count, _ = validate_csv(target, str(row["record_type"]))
            row["row_count"] = str(count)
            return
        except Exception:
            row["status"] = "planned"

    headers = {"User-Agent": USER_AGENT, "Accept": "text/csv,application/csv;q=0.9,*/*;q=0.1"}
    if row["source"] == "usgs_samples":
        key = get_usgs_api_key(config)
        if key:
            headers["X-Api-Key"] = key

    max_retries = int(config["max_retries"])
    delay = float(config["backoff_initial_seconds"])
    timeout = int(config["timeout_seconds"])
    part = target.with_suffix(target.suffix + ".part")
    last_error = ""

    for attempt in range(max_retries + 1):
        try:
            req = urllib.request.Request(str(row["url"]), headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as response, part.open("wb") as out:
                status = getattr(response, "status", 200)
                response_headers = response_headers_dict(response.headers)
                digest = hashlib.sha256()
                total = 0
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    out.write(block)
                    digest.update(block)
                    total += len(block)
            with part.open("rb") as check_fh:
                magic = check_fh.read(2)
            if magic == b"PK":
                archive = target.with_suffix(".zip")
                part.replace(archive)
                with zipfile.ZipFile(archive) as zf:
                    csv_members = [x for x in zf.namelist() if x.lower().endswith((".csv", ".txt")) and not x.endswith("/")]
                    if len(csv_members) != 1:
                        raise ValueError(f"ZIP response contained {len(csv_members)} candidate CSV files")
                    with zf.open(csv_members[0]) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                archive.unlink(missing_ok=True)
                digest_hex = sha256_file(target)
                total = target.stat().st_size
            else:
                part.replace(target)
                digest_hex = digest.hexdigest()

            row_count, header = validate_csv(target, str(row["record_type"]))
            row.update({
                "status": "success",
                "http_status": str(status),
                "content_type": response_headers.get("Content-Type", response_headers.get("content-type", "")),
                "bytes": str(total),
                "sha256": digest_hex,
                "row_count": str(row_count),
                "wqp_request_id": response_headers.get("wqp-request-id", response_headers.get("WQP-Request-ID", "")),
                "fetched_at_utc": utc_now(),
                "error": "",
            })
            sidecar = target.with_suffix(target.suffix + ".headers.json")
            with sidecar.open("w", encoding="utf-8") as fh:
                json.dump({"url": row["url"], "headers": response_headers, "header_columns": header}, fh, indent=2)
            return
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read(2000).decode("utf-8", errors="replace")
            except Exception:
                pass
            last_error = f"HTTP {exc.code}: {exc.reason}; {body[:500]}"
            retryable = exc.code in {408, 425, 429, 500, 502, 503, 504}
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.isdigit():
                delay = max(delay, float(retry_after))
            if not retryable or attempt >= max_retries:
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError, csv.Error) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt >= max_retries:
                break
        finally:
            if part.exists():
                part.unlink(missing_ok=True)
        time.sleep(delay)
        delay = min(delay * 2.0, 120.0)

    row.update({
        "status": "failed",
        "fetched_at_utc": utc_now(),
        "error": last_error[:4000],
    })


def fetch_requests(config_path: Path, config: Mapping[str, Any], only_failed: bool = False) -> Path:
    output_dir = resolve_output_dir(config_path, config)
    manifest_path = output_dir / "manifests" / "query_manifest.csv"
    if not manifest_path.exists():
        plan_requests(config_path, config)
    rows = load_manifest(manifest_path)
    if not rows:
        raise RuntimeError("Query manifest is empty")

    for index, row in enumerate(rows, start=1):
        should_fetch = row.get("status") != "success"
        if only_failed:
            should_fetch = row.get("status") == "failed"
        if not should_fetch and not bool(config.get("overwrite", False)):
            continue
        print(f"[{index}/{len(rows)}] {row['source']} {row['record_type']} {row['state']} {row['start_date']}..{row['end_date']}")
        download_one(row, output_dir, config)
        print(f"  -> {row['status']} rows={row.get('row_count','')} {row.get('error','')[:180]}")
        write_manifest(manifest_path, rows)
        time.sleep(float(config["sleep_between_requests_seconds"]))

    write_manifest(manifest_path, rows)
    successes = sum(r.get("status") == "success" for r in rows)
    failures = sum(r.get("status") == "failed" for r in rows)
    print(f"Fetch complete: {successes} successful, {failures} failed")
    return manifest_path


def adopt_local_files(config_path: Path, config: Mapping[str, Any]) -> Path:
    """Validate files placed manually at manifest paths and register them as successful."""
    output_dir = resolve_output_dir(config_path, config)
    manifest_path = output_dir / "manifests" / "query_manifest.csv"
    if not manifest_path.exists():
        plan_requests(config_path, config)
    rows = load_manifest(manifest_path)
    adopted = 0
    invalid = 0
    missing = 0
    for row in rows:
        target = output_dir / str(row.get("local_path") or "")
        if not target.exists():
            missing += 1
            continue
        try:
            row_count, header = validate_csv(target, str(row["record_type"]))
            row.update({
                "status": "success",
                "http_status": row.get("http_status", ""),
                "content_type": row.get("content_type", "") or "text/csv",
                "bytes": str(target.stat().st_size),
                "sha256": sha256_file(target),
                "row_count": str(row_count),
                "fetched_at_utc": row.get("fetched_at_utc", "") or utc_now(),
                "error": "",
            })
            sidecar = target.with_suffix(target.suffix + ".headers.json")
            if not sidecar.exists():
                with sidecar.open("w", encoding="utf-8") as fh:
                    json.dump({
                        "url": row.get("url"),
                        "headers": {},
                        "header_columns": header,
                        "note": "Local file adopted; HTTP response headers were not available.",
                    }, fh, indent=2)
            adopted += 1
        except Exception as exc:
            row.update({
                "status": "failed",
                "fetched_at_utc": utc_now(),
                "error": f"Local file failed validation: {type(exc).__name__}: {exc}"[:4000],
            })
            invalid += 1
    write_manifest(manifest_path, rows)
    print(f"Local-file adoption complete: {adopted} valid, {invalid} invalid, {missing} missing")
    return manifest_path


class HeaderAccessor:
    def __init__(self, fieldnames: Sequence[str] | None):
        self.fieldnames = list(fieldnames or [])
        self.normalized_to_actual: dict[str, str] = {}
        for name in self.fieldnames:
            normalized = normalize_header(name)
            self.normalized_to_actual.setdefault(normalized, name)

    def get(self, row: Mapping[str, Any], canonical: str) -> Optional[str]:
        for alias in ALIASES.get(canonical, [canonical]):
            actual = self.normalized_to_actual.get(normalize_header(alias))
            if actual is not None:
                value = clean_text(row.get(actual))
                if value is not None:
                    return value
        return None


def infer_provider(provider_raw: Optional[str], organization_id: Optional[str], source_system: str) -> str:
    text = (provider_raw or "").upper()
    org = (organization_id or "").upper()
    if "NWIS" in text or "USGS" in text or org.startswith("USGS") or source_system == "usgs_samples":
        return "NWIS"
    if "STORET" in text or "WQX" in text:
        return "STORET"
    return provider_raw or ("NWIS" if source_system == "usgs_samples" else "UNKNOWN")


def classify_waterbody(site_type: Optional[str], location_name: Optional[str]) -> tuple[str, int, int]:
    text = " ".join(x for x in (site_type, location_name) if x).lower()
    if re.search(r"\b(well|groundwater|ground water|aquifer|borehole)\b", text):
        return "groundwater", 0, 0
    if re.search(r"\b(wastewater|sewage|effluent|outfall|treatment plant|sewer|lagoon)\b", text):
        return "wastewater", 0, 0
    if re.search(r"\b(drinking water|distribution system|tap|finished water|public water supply)\b", text):
        return "drinking_water", 0, 0
    if re.search(r"\b(aggregate surface-water-use|aggregate water-use|water-use establishment)\b", text):
        return "water_use_aggregate", 0, 0
    if re.search(r"\b(ocean|marine|coastal|beach|estuary|bay|harbor|tidal)\b", text):
        # Coastal and recreational waters are valid surface-water records, but
        # they are outside this extractor's primary inland exposure label.
        return "coastal_or_recreational", 0, 0
    if re.search(r"\b(stream|river|canal|ditch|drain|diversion|lake|reservoir|impoundment|pond|surface water|creek|brook|arroyo|slough)\b", text):
        agricultural = int(bool(re.search(r"\b(canal|ditch|drain|irrigation|agricultur|farm|tailwater|return flow)\b", text)))
        return "surface_inland", 1, agricultural
    if re.search(r"\bspring\b", text):
        return "spring", 1, 0
    return "unknown", 0, 0


def classify_method(method_name: Optional[str], method_id: Optional[str], unit: Optional[str]) -> str:
    text = " ".join(x for x in (method_name, method_id, unit) if x).lower()
    if re.search(r"\b(qpcr|pcr|polymerase chain|dna|molecular)\b", text):
        return "molecular"
    if re.search(r"\b(colilert|colisure|idexx|defined substrate|enzyme substrate)\b", text):
        return "enzyme_substrate_mpn"
    if re.search(r"\b(membrane filter|membrane filtration|mtec|m-tec|m-coliblue|modified mtec|epa 1603|sm 9222)\b", text):
        return "membrane_filtration_cfu"
    if re.search(r"\b(most probable number|multiple tube|mpn|sm 9223)\b", text):
        return "mpn_other"
    if re.search(r"\b(culture|plate count|colony)\b", text):
        return "culture_other"
    return "unknown"


def unit_to_per_100ml(value: Optional[float], unit: Optional[str]) -> tuple[Optional[float], str, str]:
    if value is None:
        return None, "missing_value", "unknown"
    raw = (unit or "").strip()
    text = raw.lower().replace("µ", "u").replace("litres", "liters").replace("litre", "liter")
    text = re.sub(r"\s+", " ", text)
    if "log" in text:
        basis = "log_count"
        return None, "logarithmic_unit_not_converted", basis
    if "mpn" in text or "most probable" in text:
        basis = "MPN"
    elif "cfu" in text or "colony forming" in text:
        basis = "CFU"
    elif "colon" in text or "col/" in text:
        basis = "colonies"
    elif "number" in text or "count" in text or "#/" in text or "organism" in text:
        basis = "count"
    else:
        basis = "unknown"

    compact = re.sub(r"[\s{}()\[\]]+", "", text)
    compact = compact.replace("milliliters", "ml").replace("milliliter", "ml")
    compact = compact.replace("liters", "l").replace("liter", "l")
    # Common WQX forms include "MPN/100 mL", "CFU/100ml", and "#/100mL".
    if re.search(r"(?:/|per)100ml\b", compact) or "100ml" in compact:
        return value, "converted_or_already_per_100ml", basis
    if re.search(r"(?:/|per)1?ml\b", compact) or compact.endswith("/ml"):
        return value * 100.0, "converted_from_per_ml", basis
    if re.search(r"(?:/|per)l\b", compact) or compact.endswith("/l"):
        return value / 10.0, "converted_from_per_liter", basis
    return None, "incompatible_or_unrecognized_unit", basis


def parse_value_and_censor(value_raw: Optional[str], detection_condition: Optional[str], qualifier: Optional[str]) -> tuple[Optional[float], int, Optional[str], Optional[str]]:
    numeric = parse_float(value_raw)
    text = " ".join(x for x in (value_raw, detection_condition, qualifier) if x).lower()
    qualifier_text = (qualifier or "").strip().lower()
    direction: Optional[str] = None
    if (
        (value_raw or "").lstrip().startswith("<")
        or qualifier_text.startswith("<")
        or qualifier_text in {"u", "nd"}
        or re.search(r"\b(not detected|not present|no detection|non-detect|nondetect|below detection|less than|undetected|bdl)\b", text)
    ):
        direction = "left"
    elif (
        (value_raw or "").lstrip().startswith(">")
        or qualifier_text.startswith(">")
        or re.search(r"\b(greater than|above upper|too numerous|tnc|tntc)\b", text)
    ):
        direction = "right"
    return numeric, int(direction is not None), direction, text or None


def derive_detection_label(value_raw: Optional[str], numeric: Optional[float], detection_condition: Optional[str], qualifier: Optional[str]) -> tuple[Optional[int], str]:
    text = " ".join(x for x in (value_raw, detection_condition, qualifier) if x).lower().strip()
    qualifier_text = (qualifier or "").strip().lower()
    if qualifier_text in {"u", "nd"} or re.search(r"\b(not detected|not present|no detection|non-detect|nondetect|undetected|absent|negative|below detection|bdl)\b", text):
        return 0, "explicit_nondetect_text"
    if re.search(r"\b(present|positive|detected)\b", text) and not re.search(r"not detected|not present|no detection|non-detect|nondetect", text):
        return 1, "explicit_detect_text"
    if numeric is not None:
        if (value_raw or "").lstrip().startswith("<") or qualifier_text.startswith("<"):
            return 0, "left_censored_numeric"
        if numeric > 0:
            return 1, "positive_numeric_measure"
        if numeric == 0:
            return 0, "zero_numeric_measure"
    return None, "indeterminate"


def detect_qc(activity_type: Optional[str], collection_name: Optional[str], comments: Sequence[Optional[str]]) -> tuple[int, int]:
    text = " ".join(x for x in (activity_type, collection_name, *comments) if x).lower()
    duplicate = int(bool(re.search(r"\b(duplicate|replicate|split sample)\b", text)))
    qc = int(bool(re.search(
        r"\b(field blank|trip blank|equipment blank|equipment rinse|method blank|lab blank|laboratory blank|"
        r"negative control|positive control|quality control|quality-control|reagent blank|matrix spike|blank sample)\b",
        text,
    )))
    return qc, duplicate


def detect_statistical_summary(statistical_base: Optional[str], time_basis: Optional[str], result_type: Optional[str], activity_type: Optional[str]) -> int:
    text = " ".join(x for x in (statistical_base, time_basis, result_type, activity_type) if x).lower()
    if re.search(r"\b(geometric mean|arithmetic mean|median|average|summary|aggregate|30-day|30 day|monthly|annual|rolling mean)\b", text):
        return 1
    statistical_text = (statistical_base or "").strip().lower()
    time_text = (time_basis or "").strip().lower()
    harmless_statistical = {"", "none", "not applicable", "n/a", "individual", "single result", "raw"}
    harmless_time = {"", "none", "not applicable", "n/a", "instantaneous", "single sample", "grab"}
    if statistical_text not in harmless_statistical:
        return 1
    if time_text not in harmless_time:
        return 1
    return 0


def detect_invalid_result_status(result_status: Optional[str]) -> int:
    """Flag statuses that explicitly say the submitted result is unusable."""
    text = (result_status or "").strip().lower()
    return int(bool(re.search(r"\b(rejected|invalid|cancelled|canceled|withdrawn|void|failed qc|failed quality control)\b", text)))


def measurement_class(value_raw: Optional[str], value_per_100ml: Optional[float], unit_status: str, label: Optional[int]) -> str:
    text = (value_raw or "").lower()
    if value_per_100ml is not None:
        return "linear_count_per_100ml"
    if unit_status == "logarithmic_unit_not_converted":
        return "log_count"
    if re.search(r"present|absent|positive|negative", text) or label is not None:
        return "presence_absence_or_censored"
    if parse_float(value_raw) is None:
        return "nonnumeric"
    return "incompatible_unit"


def make_observation_key(record: Mapping[str, Any]) -> str:
    if record.get("result_id"):
        seed = "|".join(str(record.get(x) or "") for x in ("provider", "organization_id", "result_id"))
    else:
        seed = "|".join(str(record.get(x) or "") for x in (
            "source_system", "organization_id", "monitoring_location_id", "activity_id", "sample_date",
            "sample_time", "characteristic", "characteristic_user_supplied", "analytical_method_id",
            "result_value_raw", "unit_raw",
        ))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def make_activity_key(record: Mapping[str, Any]) -> str:
    if record.get("activity_id"):
        seed = "|".join(str(record.get(x) or "") for x in ("provider", "organization_id", "activity_id"))
    else:
        seed = "|".join(str(record.get(x) or "") for x in (
            "provider", "organization_id", "monitoring_location_id", "sample_date", "sample_time",
        ))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def collect_detection_limits(getter: Any) -> list[dict[str, Any]]:
    """Collect WQX detection-limit slots without discarding secondary limits.

    WQX 3.0 full physical/chemical files can carry at least A and B limit
    slots.  Every populated slot is preserved as JSON, while one pragmatic
    primary limit is selected for convenient flat-column analysis.
    """
    specs = [
        ("A", "detection_limit_type", "detection_limit_value", "detection_limit_unit", "detection_limit_comment"),
        ("B", "detection_limit_type_b", "detection_limit_value_b", "detection_limit_unit_b", "detection_limit_comment_b"),
    ]
    limits: list[dict[str, Any]] = []
    for slot, type_key, value_key, unit_key, comment_key in specs:
        limit_type = clean_text(getter(type_key))
        raw_value = clean_text(getter(value_key))
        unit = clean_text(getter(unit_key))
        comment = clean_text(getter(comment_key))
        if not any((limit_type, raw_value, unit, comment)):
            continue
        value_numeric = parse_float(raw_value)
        per_100ml, normalization_status, _ = unit_to_per_100ml(value_numeric, unit)
        limits.append({
            "slot": slot,
            "type": limit_type,
            "raw_value": raw_value,
            "value_numeric": value_numeric,
            "unit": unit,
            "comment": comment,
            "per_100ml": per_100ml,
            "normalization_status": normalization_status,
        })
    return merge_detection_limits(limits, [])


def detection_limit_identity(limit: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(limit.get(key) if limit.get(key) is not None else "") for key in (
        "type", "raw_value", "value_numeric", "unit", "comment", "per_100ml", "normalization_status",
    ))


def merge_detection_limits(*groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for group in groups:
        for limit in group:
            normalized = {
                "slot": clean_text(limit.get("slot")),
                "type": clean_text(limit.get("type")),
                "raw_value": clean_text(limit.get("raw_value")),
                "value_numeric": parse_float(limit.get("value_numeric")),
                "unit": clean_text(limit.get("unit")),
                "comment": clean_text(limit.get("comment")),
                "per_100ml": parse_float(limit.get("per_100ml")),
                "normalization_status": clean_text(limit.get("normalization_status")) or "missing_value_or_unit",
            }
            identity = detection_limit_identity(normalized)
            if identity in seen:
                continue
            seen.add(identity)
            merged.append(normalized)
    merged.sort(key=lambda item: (
        detection_limit_priority(item.get("type")),
        0 if item.get("per_100ml") is not None else 1,
        str(item.get("type") or ""),
        str(item.get("unit") or ""),
        str(item.get("raw_value") or ""),
    ))
    return merged


def select_detection_limit(limits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not limits:
        return {}
    return dict(min(limits, key=lambda item: (
        detection_limit_priority(item.get("type")),
        0 if item.get("per_100ml") is not None else 1,
        0 if item.get("value_numeric") is not None else 1,
        str(item.get("type") or ""),
    )))


def serialize_detection_limits(limits: Sequence[Mapping[str, Any]]) -> Optional[str]:
    if not limits:
        return None
    return json.dumps(list(limits), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def deserialize_detection_limits(value: Any) -> list[dict[str, Any]]:
    text = clean_text(value)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, dict)]


def canonicalize_result(row: Mapping[str, Any], accessor: HeaderAccessor, meta: Mapping[str, str], row_number: int) -> dict[str, Any]:
    get = lambda name: accessor.get(row, name)
    source_system = meta["source"]
    organization_id = get("organization_id")
    provider = infer_provider(get("provider"), organization_id, source_system)
    site_type = get("site_type")
    location_name = get("monitoring_location_name")
    waterbody_class, surface_flag, agricultural_flag = classify_waterbody(site_type, location_name)
    latitude = parse_float(get("latitude"))
    longitude = parse_float(get("longitude"))
    coordinate_valid = int(latitude is not None and longitude is not None and -90 <= latitude <= 90 and -180 <= longitude <= 180)
    sample_date = parse_date(get("activity_start_date"))
    sample_time = clean_text(get("activity_start_time"))
    sample_timezone = clean_text(get("activity_start_timezone"))
    date_valid = int(sample_date is not None)
    temporal_precision = "datetime" if sample_date and sample_time else ("date_only" if sample_date else "unknown")
    sample_datetime_text = None
    if sample_date:
        sample_datetime_text = sample_date + (f"T{sample_time}" if sample_time else "") + (f" {sample_timezone}" if sample_timezone else "")

    value_raw = get("result_measure")
    detection_condition = get("result_detection_condition")
    qualifier = get("result_qualifier")
    numeric, is_censored, censor_direction, _ = parse_value_and_censor(value_raw, detection_condition, qualifier)
    label, label_rule = derive_detection_label(value_raw, numeric, detection_condition, qualifier)
    unit_raw = get("result_unit")
    value_per_100ml, unit_status, enumeration_basis = unit_to_per_100ml(numeric, unit_raw)
    detection_limits = collect_detection_limits(get)
    selected_limit = select_detection_limit(detection_limits)
    dl_value = selected_limit.get("value_numeric") if selected_limit else None
    dl_unit = selected_limit.get("unit") if selected_limit else None
    dl_per_100ml = selected_limit.get("per_100ml") if selected_limit else None
    dl_status = selected_limit.get("normalization_status") if selected_limit else "missing_value_or_unit"
    method_name = get("analytical_method_name")
    method_id = get("analytical_method_id")
    method_family = classify_method(method_name, method_id, unit_raw)
    qc, duplicate_sample = detect_qc(get("activity_type"), get("sample_collection_method_name"), [get("activity_comment"), get("result_comment"), get("laboratory_comment")])
    statistical_summary = detect_statistical_summary(get("statistical_base"), get("time_basis"), get("result_value_type"), get("activity_type"))
    invalid_result_status = detect_invalid_result_status(get("result_status"))
    individual = int(not qc and not statistical_summary and not invalid_result_status)
    media = get("activity_media")
    is_water = int(bool(media and "water" in media.lower()))

    record: dict[str, Any] = {
        "source_system": source_system,
        "provider": provider,
        "organization_id": organization_id,
        "organization_name": get("organization_name"),
        "project_id": get("project_id"),
        "project_name": get("project_name"),
        "monitoring_location_id": get("monitoring_location_id"),
        "monitoring_location_name": location_name,
        "site_type": site_type,
        "waterbody_class": waterbody_class,
        "is_surface_water_candidate": surface_flag,
        "is_agricultural_water_candidate": agricultural_flag,
        "latitude": latitude,
        "longitude": longitude,
        "coordinate_valid": coordinate_valid,
        "coordinate_scope": "monitoring_location_coordinate_not_sample_point",
        "horizontal_datum": get("horizontal_datum"),
        "horizontal_accuracy_value": parse_float(get("horizontal_accuracy_value")),
        "horizontal_accuracy_unit": get("horizontal_accuracy_unit"),
        "horizontal_collection_method": get("horizontal_collection_method"),
        "state_code": meta.get("state") or get("state_code"),
        "county_code": get("county_code"),
        "country_code": get("country_code") or "US",
        "hydrologic_unit": get("hydrologic_unit"),
        "activity_id": get("activity_id"),
        "activity_type": get("activity_type"),
        "activity_media": media,
        "activity_media_subdivision": get("activity_media_subdivision"),
        "sample_date": sample_date,
        "sample_time": sample_time,
        "sample_timezone": sample_timezone,
        "sample_datetime_text": sample_datetime_text,
        "temporal_precision": temporal_precision,
        "date_valid": date_valid,
        "activity_depth_value": parse_float(get("activity_depth_value")),
        "activity_depth_unit": get("activity_depth_unit"),
        "sample_collection_method_id": get("sample_collection_method_id"),
        "sample_collection_method_name": get("sample_collection_method_name"),
        "activity_comment": get("activity_comment"),
        "result_id": get("result_id"),
        "result_status": get("result_status"),
        "result_value_type": get("result_value_type"),
        "characteristic": get("characteristic"),
        "characteristic_user_supplied": get("characteristic_user_supplied"),
        "subject_taxon": get("subject_taxon"),
        "usgs_pcode": get("usgs_pcode"),
        "result_detection_condition": detection_condition,
        "result_value_raw": value_raw,
        "result_value_numeric": numeric,
        "result_qualifier": qualifier,
        "label_detected": label,
        "label_rule": label_rule,
        "is_censored": is_censored,
        "censor_direction": censor_direction,
        "enumeration_basis": enumeration_basis,
        "unit_raw": unit_raw,
        "value_per_100ml": value_per_100ml,
        "unit_normalization_status": unit_status,
        "measurement_class": measurement_class(value_raw, value_per_100ml, unit_status, label),
        "sample_fraction": get("sample_fraction"),
        "analytical_method_id": method_id,
        "analytical_method_context": get("analytical_method_context"),
        "analytical_method_name": method_name,
        "method_family": method_family,
        "laboratory_name": get("laboratory_name"),
        "detection_limit_type": selected_limit.get("type") if selected_limit else None,
        "detection_limit_value": dl_value,
        "detection_limit_unit": dl_unit,
        "detection_limit_per_100ml": dl_per_100ml,
        "detection_limit_normalization_status": dl_status,
        "detection_limit_comment": selected_limit.get("comment") if selected_limit else None,
        "n_detection_limits": len(detection_limits),
        "detection_limits_json": serialize_detection_limits(detection_limits),
        "result_comment": get("result_comment"),
        "laboratory_comment": get("laboratory_comment"),
        "statistical_base": get("statistical_base"),
        "time_basis": get("time_basis"),
        "weight_basis": get("weight_basis"),
        "temperature_basis": get("temperature_basis"),
        "is_quality_control_sample": qc,
        "is_duplicate_sample": duplicate_sample,
        "is_statistical_summary": statistical_summary,
        "is_invalid_result_status": invalid_result_status,
        "is_individual_sample_result": individual,
        "query_state": meta.get("state"),
        "query_start_date": meta.get("start_date"),
        "query_end_date": meta.get("end_date"),
        "raw_files": meta.get("local_path"),
        "raw_first_row_number": row_number,
        "duplicate_count": 1,
        "label_conflict": 0,
        "value_conflict": 0,
    }
    record["activity_key"] = make_activity_key(record)
    record["observation_key"] = make_observation_key(record)

    exclusion: list[str] = []
    if not coordinate_valid:
        exclusion.append("missing_or_invalid_coordinate")
    if not date_valid:
        exclusion.append("missing_or_invalid_date")
    if not is_water:
        exclusion.append("not_water_media")
    if not surface_flag:
        exclusion.append("not_inland_surface_water_candidate")
    if qc:
        exclusion.append("quality_control_sample")
    if duplicate_sample:
        exclusion.append("duplicate_or_replicate_sample")
    if statistical_summary:
        exclusion.append("statistical_summary_not_individual_sample")
    if invalid_result_status:
        exclusion.append("invalid_or_rejected_result_status")
    if label is None:
        exclusion.append("indeterminate_detection_label")
    if value_per_100ml is None:
        exclusion.append("no_linear_count_per_100ml")
    if censor_direction == "right":
        exclusion.append("right_censored_quantitative_value")

    common_ok = coordinate_valid and date_valid and is_water and surface_flag and not qc and not duplicate_sample and not statistical_summary and not invalid_result_status
    record["include_primary_detection"] = int(bool(common_ok and label is not None))
    record["include_primary_quantitative"] = int(bool(common_ok and value_per_100ml is not None and censor_direction != "right"))
    record["exclusion_reasons"] = ";".join(exclusion)
    return record


def sqlite_type(column: str) -> str:
    if column in {
        "latitude", "longitude", "horizontal_accuracy_value", "activity_depth_value", "result_value_numeric",
        "value_per_100ml", "detection_limit_value", "detection_limit_per_100ml",
    }:
        return "REAL"
    if column in {
        "is_surface_water_candidate", "is_agricultural_water_candidate", "coordinate_valid", "date_valid",
        "label_detected", "is_censored", "is_quality_control_sample", "is_duplicate_sample",
        "is_statistical_summary", "is_invalid_result_status", "is_individual_sample_result", "include_primary_detection",
        "include_primary_quantitative", "raw_first_row_number", "duplicate_count", "label_conflict", "value_conflict",
        "n_detection_limits",
    }:
        return "INTEGER"
    return "TEXT"


def init_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    definitions = ",\n".join(f'"{col}" {sqlite_type(col)}' for col in RESULT_COLUMNS)
    conn.execute(f"CREATE TABLE results ({definitions}, PRIMARY KEY (observation_key))")
    conn.execute("CREATE INDEX idx_results_activity ON results(activity_key)")
    conn.execute("CREATE INDEX idx_results_site_date ON results(monitoring_location_id, sample_date)")
    conn.execute("CREATE INDEX idx_results_state_date ON results(query_state, sample_date)")
    conn.execute("CREATE INDEX idx_results_provider ON results(provider)")
    return conn


def values_equal(a: Any, b: Any, tolerance: float = 1e-9) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=tolerance, abs_tol=tolerance)
    return str(a) == str(b)


def detection_limit_priority(value: Any) -> int:
    text = (clean_text(value) or "").lower()
    for key, priority in DL_PRIORITY.items():
        if key and key in text:
            return priority
    return DL_PRIORITY[""]


def merge_records(existing: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    merged["duplicate_count"] = int(existing.get("duplicate_count") or 1) + int(new.get("duplicate_count") or 1)
    old_files = [x for x in str(existing.get("raw_files") or "").split("|") if x]
    new_files = [x for x in str(new.get("raw_files") or "").split("|") if x]
    merged["raw_files"] = "|".join(dict.fromkeys(old_files + new_files))

    for col in RESULT_COLUMNS:
        if col in {"duplicate_count", "raw_files", "label_conflict", "value_conflict"}:
            continue
        old = existing.get(col)
        fresh = new.get(col)
        if old in (None, "") and fresh not in (None, ""):
            merged[col] = fresh

    if existing.get("label_detected") is not None and new.get("label_detected") is not None and existing.get("label_detected") != new.get("label_detected"):
        merged["label_detected"] = None
        merged["label_rule"] = "conflicting_duplicate_rows"
        merged["label_conflict"] = 1
        merged["include_primary_detection"] = 0
        reasons = [x for x in str(merged.get("exclusion_reasons") or "").split(";") if x]
        if "conflicting_duplicate_labels" not in reasons:
            reasons.append("conflicting_duplicate_labels")
        merged["exclusion_reasons"] = ";".join(reasons)
    else:
        merged["label_conflict"] = max(int(existing.get("label_conflict") or 0), int(new.get("label_conflict") or 0))

    if existing.get("value_per_100ml") is not None and new.get("value_per_100ml") is not None and not values_equal(existing.get("value_per_100ml"), new.get("value_per_100ml")):
        merged["value_conflict"] = 1
        merged["include_primary_quantitative"] = 0
        reasons = [x for x in str(merged.get("exclusion_reasons") or "").split(";") if x]
        if "conflicting_duplicate_values" not in reasons:
            reasons.append("conflicting_duplicate_values")
        merged["exclusion_reasons"] = ";".join(reasons)
    else:
        merged["value_conflict"] = max(int(existing.get("value_conflict") or 0), int(new.get("value_conflict") or 0))

    combined_limits = merge_detection_limits(
        deserialize_detection_limits(existing.get("detection_limits_json")),
        deserialize_detection_limits(new.get("detection_limits_json")),
    )
    selected_limit = select_detection_limit(combined_limits)
    merged["n_detection_limits"] = len(combined_limits)
    merged["detection_limits_json"] = serialize_detection_limits(combined_limits)
    if selected_limit:
        merged["detection_limit_type"] = selected_limit.get("type")
        merged["detection_limit_value"] = selected_limit.get("value_numeric")
        merged["detection_limit_unit"] = selected_limit.get("unit")
        merged["detection_limit_per_100ml"] = selected_limit.get("per_100ml")
        merged["detection_limit_normalization_status"] = selected_limit.get("normalization_status")
        merged["detection_limit_comment"] = selected_limit.get("comment")
    return merged


def insert_record(conn: sqlite3.Connection, record: Mapping[str, Any]) -> None:
    placeholders = ",".join("?" for _ in RESULT_COLUMNS)
    cols = ",".join(f'"{x}"' for x in RESULT_COLUMNS)
    values = [record.get(col) for col in RESULT_COLUMNS]
    try:
        conn.execute(f"INSERT INTO results ({cols}) VALUES ({placeholders})", values)
    except sqlite3.IntegrityError:
        existing_row = conn.execute("SELECT * FROM results WHERE observation_key=?", (record["observation_key"],)).fetchone()
        if existing_row is None:
            raise
        merged = merge_records(dict(existing_row), record)
        assignments = ",".join(f'"{col}"=?' for col in RESULT_COLUMNS if col != "observation_key")
        update_values = [merged.get(col) for col in RESULT_COLUMNS if col != "observation_key"] + [record["observation_key"]]
        conn.execute(f"UPDATE results SET {assignments} WHERE observation_key=?", update_values)


def find_successful_files(output_dir: Path, manifest_rows: Sequence[Mapping[str, str]], record_types: set[str]) -> list[tuple[Path, Mapping[str, str]]]:
    result: list[tuple[Path, Mapping[str, str]]] = []
    for meta in manifest_rows:
        if meta.get("status") != "success" or meta.get("record_type") not in record_types:
            continue
        path = output_dir / str(meta["local_path"])
        if path.exists():
            result.append((path, meta))
    return result


def process_result_files(conn: sqlite3.Connection, files: Sequence[tuple[Path, Mapping[str, str]]]) -> dict[str, int]:
    stats = Counter()
    for file_index, (path, meta) in enumerate(files, start=1):
        print(f"Parsing result file [{file_index}/{len(files)}]: {path}")
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            accessor = HeaderAccessor(reader.fieldnames)
            for row_number, row in enumerate(reader, start=2):
                stats["raw_rows"] += 1
                record = canonicalize_result(row, accessor, meta, row_number)
                insert_record(conn, record)
                if stats["raw_rows"] % 10000 == 0:
                    conn.commit()
        conn.commit()
        stats["files"] += 1
    stats["unique_results"] = conn.execute("SELECT COUNT(*) FROM results").fetchone()[0]
    stats["duplicates_collapsed"] = stats["raw_rows"] - stats["unique_results"]
    return dict(stats)


def canonicalize_station(row: Mapping[str, Any], accessor: HeaderAccessor, meta: Mapping[str, str]) -> dict[str, Any]:
    get = lambda name: accessor.get(row, name)
    org = get("organization_id")
    provider = infer_provider(get("provider"), org, meta["source"])
    site_type = get("site_type")
    name = get("monitoring_location_name")
    wb_class, surface, ag = classify_waterbody(site_type, name)
    lat = parse_float(get("latitude"))
    lon = parse_float(get("longitude"))
    return {
        "provider": provider,
        "organization_id": org,
        "organization_name": get("organization_name"),
        "monitoring_location_id": get("monitoring_location_id"),
        "monitoring_location_name": name,
        "site_type": site_type,
        "waterbody_class": wb_class,
        "is_surface_water_candidate": surface,
        "is_agricultural_water_candidate": ag,
        "latitude": lat,
        "longitude": lon,
        "coordinate_valid": int(lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180),
        "horizontal_datum": get("horizontal_datum"),
        "horizontal_accuracy_value": parse_float(get("horizontal_accuracy_value")),
        "horizontal_accuracy_unit": get("horizontal_accuracy_unit"),
        "horizontal_collection_method": get("horizontal_collection_method"),
        "state_code": meta.get("state") or get("state_code"),
        "county_code": get("county_code"),
        "country_code": get("country_code") or "US",
        "hydrologic_unit": get("hydrologic_unit"),
    }


def load_station_metadata(files: Sequence[tuple[Path, Mapping[str, str]]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    sites: dict[tuple[str, str, str], dict[str, Any]] = {}
    for path, meta in files:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            accessor = HeaderAccessor(reader.fieldnames)
            for row in reader:
                station = canonicalize_station(row, accessor, meta)
                key = (
                    str(station.get("provider") or ""),
                    str(station.get("organization_id") or ""),
                    str(station.get("monitoring_location_id") or ""),
                )
                if not key[2]:
                    continue
                if key not in sites:
                    sites[key] = station
                else:
                    for field, value in station.items():
                        if sites[key].get(field) in (None, "") and value not in (None, ""):
                            sites[key][field] = value
    return sites


def enrich_results_from_stations(conn: sqlite3.Connection, station_meta: Mapping[tuple[str, str, str], Mapping[str, Any]]) -> int:
    updated = 0
    cursor = conn.execute("SELECT observation_key, provider, organization_id, monitoring_location_id, latitude, longitude, site_type FROM results")
    for row in cursor:
        key = (str(row["provider"] or ""), str(row["organization_id"] or ""), str(row["monitoring_location_id"] or ""))
        station = station_meta.get(key)
        if not station:
            # Organization IDs can differ in a station profile; fall back to provider+location.
            candidates = [v for k, v in station_meta.items() if k[0] == key[0] and k[2] == key[2]]
            station = candidates[0] if len(candidates) == 1 else None
        if not station:
            continue
        assignments: dict[str, Any] = {}
        for field in (
            "organization_name", "monitoring_location_name", "site_type", "waterbody_class",
            "is_surface_water_candidate", "is_agricultural_water_candidate", "latitude", "longitude",
            "coordinate_valid", "horizontal_datum", "horizontal_accuracy_value", "horizontal_accuracy_unit",
            "horizontal_collection_method", "state_code", "county_code", "country_code", "hydrologic_unit",
        ):
            current = conn.execute(f'SELECT "{field}" FROM results WHERE observation_key=?', (row["observation_key"],)).fetchone()[0]
            if current in (None, "") and station.get(field) not in (None, ""):
                assignments[field] = station.get(field)
        if assignments:
            sql = ",".join(f'"{k}"=?' for k in assignments)
            conn.execute(f"UPDATE results SET {sql} WHERE observation_key=?", [*assignments.values(), row["observation_key"]])
            updated += 1
    conn.commit()
    return updated


def write_csv_from_query(conn: sqlite3.Connection, sql: str, path: Path, params: Sequence[Any] = ()) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    cursor = conn.execute(sql, params)
    headers = [x[0] for x in cursor.description]
    temp = path.with_suffix(path.suffix + ".tmp")
    count = 0
    with temp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        for row in cursor:
            writer.writerow(["" if value is None else value for value in row])
            count += 1
    temp.replace(path)
    return count


def export_clean_tables(conn: sqlite3.Connection, output_dir: Path) -> dict[str, int]:
    clean_dir = output_dir / "clean"
    counts: dict[str, int] = {}
    result_cols = ", ".join(f'"{c}"' for c in RESULT_COLUMNS)
    counts["results"] = write_csv_from_query(
        conn,
        f"SELECT {result_cols} FROM results ORDER BY sample_date, query_state, monitoring_location_id, activity_id, observation_key",
        clean_dir / "ecoli_results_analysis_ready.csv",
    )

    activity_sql = """
    SELECT
      activity_key,
      MIN(provider) AS provider,
      MIN(organization_id) AS organization_id,
      MIN(organization_name) AS organization_name,
      MIN(monitoring_location_id) AS monitoring_location_id,
      MIN(monitoring_location_name) AS monitoring_location_name,
      MIN(site_type) AS site_type,
      MIN(waterbody_class) AS waterbody_class,
      MAX(is_surface_water_candidate) AS is_surface_water_candidate,
      MAX(is_agricultural_water_candidate) AS is_agricultural_water_candidate,
      MIN(latitude) AS latitude,
      MIN(longitude) AS longitude,
      MAX(coordinate_valid) AS coordinate_valid,
      MIN(state_code) AS state_code,
      MIN(county_code) AS county_code,
      MIN(hydrologic_unit) AS hydrologic_unit,
      MIN(sample_date) AS sample_date,
      MIN(sample_time) AS sample_time,
      MIN(sample_timezone) AS sample_timezone,
      MIN(activity_type) AS activity_type,
      MIN(activity_media) AS activity_media,
      COUNT(*) AS n_result_records,
      SUM(CASE WHEN label_detected IS NOT NULL THEN 1 ELSE 0 END) AS n_determinate_labels,
      SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END) AS n_detected_results,
      SUM(CASE WHEN label_detected=0 THEN 1 ELSE 0 END) AS n_nondetect_results,
      CASE WHEN SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END)>0 THEN 1
           WHEN SUM(CASE WHEN label_detected=0 THEN 1 ELSE 0 END)>0 THEN 0 ELSE NULL END AS label_detected_any,
      SUM(CASE WHEN value_per_100ml IS NOT NULL THEN 1 ELSE 0 END) AS n_quantitative_results,
      MIN(value_per_100ml) AS min_value_per_100ml,
      AVG(value_per_100ml) AS mean_value_per_100ml,
      MAX(value_per_100ml) AS max_value_per_100ml,
      GROUP_CONCAT(DISTINCT method_family) AS method_families,
      GROUP_CONCAT(DISTINCT unit_raw) AS units_raw,
      MAX(is_quality_control_sample) AS any_quality_control_sample,
      MAX(is_duplicate_sample) AS any_duplicate_or_replicate,
      MAX(is_statistical_summary) AS any_statistical_summary,
      MAX(is_invalid_result_status) AS any_invalid_result_status,
      MAX(include_primary_detection) AS include_primary_detection,
      MAX(include_primary_quantitative) AS include_primary_quantitative,
      SUM(CASE WHEN include_primary_detection=1 THEN 1 ELSE 0 END) AS n_primary_detection_results,
      SUM(CASE WHEN include_primary_detection=1 AND label_detected=1 THEN 1 ELSE 0 END) AS n_primary_detected_results,
      SUM(CASE WHEN include_primary_detection=1 AND label_detected=0 THEN 1 ELSE 0 END) AS n_primary_nondetect_results,
      SUM(CASE WHEN include_primary_quantitative=1 THEN 1 ELSE 0 END) AS n_primary_quantitative_results,
      CASE WHEN MAX(CASE WHEN include_primary_detection=1 THEN label_detected END)=1 THEN 1
           WHEN MAX(CASE WHEN include_primary_detection=1 THEN label_detected END)=0 THEN 0 ELSE NULL END AS primary_label_detected,
      MIN(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_min_value_per_100ml,
      AVG(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_mean_value_per_100ml,
      MAX(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_max_value_per_100ml,
      GROUP_CONCAT(DISTINCT CASE WHEN include_primary_detection=1 THEN method_family END) AS primary_method_families,
      MIN(query_state) AS query_state
    FROM results
    GROUP BY activity_key
    ORDER BY sample_date, query_state, monitoring_location_id, activity_key
    """
    counts["activities"] = write_csv_from_query(conn, activity_sql, clean_dir / "ecoli_activity_labels.csv")

    site_day_sql = """
    SELECT
      LOWER(HEX(RANDOMBLOB(16))) AS row_id_unused,
      provider,
      organization_id,
      monitoring_location_id,
      MIN(monitoring_location_name) AS monitoring_location_name,
      MIN(site_type) AS site_type,
      MIN(waterbody_class) AS waterbody_class,
      MAX(is_surface_water_candidate) AS is_surface_water_candidate,
      MAX(is_agricultural_water_candidate) AS is_agricultural_water_candidate,
      MIN(latitude) AS latitude,
      MIN(longitude) AS longitude,
      MAX(coordinate_valid) AS coordinate_valid,
      MIN(state_code) AS state_code,
      MIN(county_code) AS county_code,
      MIN(hydrologic_unit) AS hydrologic_unit,
      sample_date,
      COUNT(DISTINCT activity_key) AS n_activities,
      COUNT(*) AS n_result_records,
      SUM(CASE WHEN label_detected IS NOT NULL THEN 1 ELSE 0 END) AS n_determinate_results,
      SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END) AS n_detected_results,
      CASE WHEN SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END)>0 THEN 1
           WHEN SUM(CASE WHEN label_detected=0 THEN 1 ELSE 0 END)>0 THEN 0 ELSE NULL END AS label_detected_any,
      SUM(CASE WHEN value_per_100ml IS NOT NULL THEN 1 ELSE 0 END) AS n_quantitative_results,
      MIN(value_per_100ml) AS min_value_per_100ml,
      AVG(value_per_100ml) AS mean_value_per_100ml,
      MAX(value_per_100ml) AS max_value_per_100ml,
      MAX(include_primary_detection) AS include_primary_detection,
      MAX(include_primary_quantitative) AS include_primary_quantitative,
      SUM(CASE WHEN include_primary_detection=1 THEN 1 ELSE 0 END) AS n_primary_detection_results,
      SUM(CASE WHEN include_primary_detection=1 AND label_detected=1 THEN 1 ELSE 0 END) AS n_primary_detected_results,
      SUM(CASE WHEN include_primary_detection=1 AND label_detected=0 THEN 1 ELSE 0 END) AS n_primary_nondetect_results,
      SUM(CASE WHEN include_primary_quantitative=1 THEN 1 ELSE 0 END) AS n_primary_quantitative_results,
      CASE WHEN MAX(CASE WHEN include_primary_detection=1 THEN label_detected END)=1 THEN 1
           WHEN MAX(CASE WHEN include_primary_detection=1 THEN label_detected END)=0 THEN 0 ELSE NULL END AS primary_label_detected,
      MIN(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_min_value_per_100ml,
      AVG(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_mean_value_per_100ml,
      MAX(CASE WHEN include_primary_quantitative=1 THEN value_per_100ml END) AS primary_max_value_per_100ml,
      GROUP_CONCAT(DISTINCT method_family) AS method_families,
      GROUP_CONCAT(DISTINCT CASE WHEN include_primary_detection=1 THEN method_family END) AS primary_method_families,
      MIN(query_state) AS query_state
    FROM results
    WHERE monitoring_location_id IS NOT NULL AND sample_date IS NOT NULL
    GROUP BY provider, organization_id, monitoring_location_id, sample_date
    ORDER BY sample_date, query_state, monitoring_location_id
    """
    site_day_path = clean_dir / "ecoli_site_day_labels.csv"
    # Replace the intentionally unstable first column with a deterministic key after export.
    temp_path = clean_dir / ".ecoli_site_day_temp.csv"
    write_csv_from_query(conn, site_day_sql, temp_path)
    counts["site_days"] = add_deterministic_site_day_key(temp_path, site_day_path)
    temp_path.unlink(missing_ok=True)

    sites_sql = """
    SELECT
      provider,
      organization_id,
      monitoring_location_id,
      MIN(organization_name) AS organization_name,
      MIN(monitoring_location_name) AS monitoring_location_name,
      MIN(site_type) AS site_type,
      MIN(waterbody_class) AS waterbody_class,
      MAX(is_surface_water_candidate) AS is_surface_water_candidate,
      MAX(is_agricultural_water_candidate) AS is_agricultural_water_candidate,
      MIN(latitude) AS latitude,
      MIN(longitude) AS longitude,
      MAX(coordinate_valid) AS coordinate_valid,
      MIN(horizontal_datum) AS horizontal_datum,
      MIN(horizontal_accuracy_value) AS horizontal_accuracy_value,
      MIN(horizontal_accuracy_unit) AS horizontal_accuracy_unit,
      MIN(horizontal_collection_method) AS horizontal_collection_method,
      MIN(state_code) AS state_code,
      MIN(county_code) AS county_code,
      MIN(country_code) AS country_code,
      MIN(hydrologic_unit) AS hydrologic_unit,
      MIN(sample_date) AS first_sample_date,
      MAX(sample_date) AS last_sample_date,
      COUNT(*) AS n_result_records,
      COUNT(DISTINCT activity_key) AS n_activities,
      COUNT(DISTINCT sample_date) AS n_sample_days,
      SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END) AS n_detected_results,
      SUM(CASE WHEN include_primary_detection=1 THEN 1 ELSE 0 END) AS n_primary_detection_results,
      COUNT(DISTINCT CASE WHEN include_primary_detection=1 THEN sample_date END) AS n_primary_sample_days,
      COUNT(DISTINCT CASE WHEN include_primary_detection=1 AND label_detected=1 THEN sample_date END) AS n_primary_positive_sample_days,
      COUNT(DISTINCT CASE WHEN include_primary_detection=1 AND label_detected=0 THEN sample_date END) AS n_primary_negative_sample_days,
      MAX(include_primary_detection) AS has_primary_detection_label
    FROM results
    WHERE monitoring_location_id IS NOT NULL
    GROUP BY provider, organization_id, monitoring_location_id
    ORDER BY state_code, monitoring_location_id
    """
    counts["sites"] = write_csv_from_query(conn, sites_sql, clean_dir / "ecoli_sites.csv")
    return counts


def add_deterministic_site_day_key(input_path: Path, output_path: Path) -> int:
    count = 0
    with input_path.open("r", encoding="utf-8-sig", newline="") as src, output_path.open("w", encoding="utf-8", newline="") as dst:
        reader = csv.DictReader(src)
        if reader.fieldnames is None:
            return 0
        fields = ["site_day_key"] + [x for x in reader.fieldnames if x != "row_id_unused"]
        writer = csv.DictWriter(dst, fieldnames=fields)
        writer.writeheader()
        for row in reader:
            seed = "|".join(str(row.get(x) or "") for x in ("provider", "organization_id", "monitoring_location_id", "sample_date"))
            out = {k: v for k, v in row.items() if k != "row_id_unused"}
            out["site_day_key"] = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
            writer.writerow(out)
            count += 1
    return count


def query_scalar(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return row[0] if row else None


def top_values(conn: sqlite3.Connection, column: str, limit: int = 25) -> list[dict[str, Any]]:
    rows = conn.execute(
        f'SELECT COALESCE("{column}", "<missing>") AS value, COUNT(*) AS n FROM results GROUP BY COALESCE("{column}", "<missing>") ORDER BY n DESC, value LIMIT ?',
        (limit,),
    ).fetchall()
    return [{"value": r[0], "n": r[1]} for r in rows]


def parse_count_csv(path: Path) -> Optional[int]:
    """Parse a USGS Samples API count response conservatively.

    Count profiles normally return one count column.  This routine deliberately
    selects one recognized count field rather than adding every numeric column,
    which would overcount a response that also contained page or group counts.
    Multiple rows in the selected field are summed because some APIs return
    grouped count rows.
    """
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)
            if not rows:
                return 0
            fields = reader.fieldnames or []
            by_normalized = {normalize_header(field): field for field in fields}
            priorities = (
                "count", "resultcount", "totalcount", "totalrecordcount",
                "recordcount", "numberofresults", "totalresults",
            )
            selected = next((by_normalized[name] for name in priorities if name in by_normalized), None)
            if selected is None:
                count_like = [field for field in fields if normalize_header(field).endswith("count")]
                selected = count_like[0] if len(count_like) == 1 else None
            if selected is not None:
                values: list[int] = []
                for row in rows:
                    number = parse_float(row.get(selected))
                    if number is not None and number >= 0 and float(number).is_integer():
                        values.append(int(number))
                if values:
                    return sum(values)
            # Last resort: accept a single non-negative integer cell only.
            if len(rows) == 1:
                numeric_cells = [parse_float(v) for v in rows[0].values()]
                numeric_cells = [x for x in numeric_cells if x is not None and x >= 0 and float(x).is_integer()]
                if len(numeric_cells) == 1:
                    return int(numeric_cells[0])
    except Exception:
        return None
    return None


def write_usgs_completeness_report(conn: sqlite3.Connection, output_dir: Path, manifest_rows: Sequence[Mapping[str, str]]) -> int:
    report_path = output_dir / "qc" / "usgs_count_comparison.csv"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "state", "start_date", "end_date", "usgs_samples_api_count", "wqp_nwis_unique_result_count",
        "difference_wqp_minus_usgs", "relative_difference", "count_file", "interpretation",
    ]
    count_rows = [r for r in manifest_rows if r.get("source") == "usgs_samples" and r.get("record_type") == "count" and r.get("status") == "success"]
    with report_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for meta in count_rows:
            path = output_dir / str(meta["local_path"])
            expected = parse_count_csv(path)
            observed = query_scalar(
                conn,
                "SELECT COUNT(*) FROM results WHERE provider='NWIS' AND query_state=? AND query_start_date=? AND query_end_date=?",
                (meta["state"], meta["start_date"], meta["end_date"]),
            )
            difference = None if expected is None else int(observed) - int(expected)
            relative = None if expected in (None, 0) else difference / expected
            if expected is None:
                interpretation = "Could not parse count response"
            elif difference == 0:
                interpretation = "Exact match"
            elif abs(relative or 0) <= 0.01:
                interpretation = "Within 1%; inspect duplicates/profile semantics"
            else:
                interpretation = "Material mismatch; inspect API filters, failed chunks, and result identifiers"
            writer.writerow({
                "state": meta["state"],
                "start_date": meta["start_date"],
                "end_date": meta["end_date"],
                "usgs_samples_api_count": "" if expected is None else expected,
                "wqp_nwis_unique_result_count": observed,
                "difference_wqp_minus_usgs": "" if difference is None else difference,
                "relative_difference": "" if relative is None else f"{relative:.8f}",
                "count_file": meta["local_path"],
                "interpretation": interpretation,
            })
    return len(count_rows)


def write_schema_inventory(output_dir: Path, manifest_rows: Sequence[Mapping[str, str]]) -> dict[str, int]:
    """Inventory every raw header and show whether the canonical mapper recognizes it."""
    reverse: dict[str, list[str]] = defaultdict(list)
    for canonical, aliases in ALIASES.items():
        for alias in aliases:
            normalized = normalize_header(alias)
            if canonical not in reverse[normalized]:
                reverse[normalized].append(canonical)

    path = output_dir / "qc" / "raw_schema_inventory.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "source", "record_type", "state", "start_date", "end_date", "local_path",
        "column_position", "raw_column", "normalized_column", "canonical_field", "mapped",
    ]
    stats = Counter()
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for meta in manifest_rows:
            if meta.get("status") != "success" or meta.get("record_type") not in {"result", "result_direct", "station"}:
                continue
            raw_path = output_dir / str(meta.get("local_path") or "")
            if not raw_path.exists():
                continue
            try:
                with raw_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as raw_fh:
                    header = next(csv.reader(raw_fh), [])
            except Exception:
                header = []
            for position, raw_column in enumerate(header, start=1):
                normalized = normalize_header(raw_column)
                matches = reverse.get(normalized, [])
                mapped = int(bool(matches))
                writer.writerow({
                    "source": meta.get("source"),
                    "record_type": meta.get("record_type"),
                    "state": meta.get("state"),
                    "start_date": meta.get("start_date"),
                    "end_date": meta.get("end_date"),
                    "local_path": meta.get("local_path"),
                    "column_position": position,
                    "raw_column": raw_column,
                    "normalized_column": normalized,
                    "canonical_field": "|".join(matches),
                    "mapped": mapped,
                })
                stats["header_columns"] += 1
                stats["mapped_header_columns"] += mapped
                stats["unmapped_header_columns"] += 1 - mapped
            stats["files_inventoried"] += 1
    return dict(stats)


def write_additional_qc_tables(conn: sqlite3.Connection, output_dir: Path) -> dict[str, int]:
    """Write complete frequency and coverage tables beyond the compact JSON summary."""
    qc_dir = output_dir / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}

    counts["method_unit_profiles"] = write_csv_from_query(conn, """
      SELECT provider, query_state, method_family, enumeration_basis, unit_raw,
             result_detection_condition, label_detected, include_primary_detection,
             include_primary_quantitative, COUNT(*) AS n_results
      FROM results
      GROUP BY provider, query_state, method_family, enumeration_basis, unit_raw,
               result_detection_condition, label_detected, include_primary_detection,
               include_primary_quantitative
      ORDER BY n_results DESC, provider, query_state
    """, qc_dir / "method_unit_profile_counts.csv")

    counts["site_type_profiles"] = write_csv_from_query(conn, """
      SELECT provider, query_state, waterbody_class, site_type,
             is_surface_water_candidate, is_agricultural_water_candidate,
             COUNT(*) AS n_results,
             COUNT(DISTINCT monitoring_location_id) AS n_sites,
             SUM(CASE WHEN include_primary_detection=1 THEN 1 ELSE 0 END) AS n_primary_results
      FROM results
      GROUP BY provider, query_state, waterbody_class, site_type,
               is_surface_water_candidate, is_agricultural_water_candidate
      ORDER BY n_results DESC, provider, query_state
    """, qc_dir / "site_type_profile_counts.csv")

    counts["temporal_coverage"] = write_csv_from_query(conn, """
      SELECT query_state, provider, SUBSTR(sample_date, 1, 4) AS sample_year,
             COUNT(*) AS n_results,
             COUNT(DISTINCT monitoring_location_id) AS n_sites,
             COUNT(DISTINCT provider || '|' || COALESCE(organization_id,'') || '|' ||
                            COALESCE(monitoring_location_id,'') || '|' || COALESCE(sample_date,'')) AS n_site_days,
             SUM(CASE WHEN label_detected=1 THEN 1 ELSE 0 END) AS n_detected_results,
             SUM(CASE WHEN include_primary_detection=1 THEN 1 ELSE 0 END) AS n_primary_results,
             SUM(CASE WHEN include_primary_detection=1 AND label_detected=1 THEN 1 ELSE 0 END) AS n_primary_detected_results
      FROM results
      GROUP BY query_state, provider, SUBSTR(sample_date, 1, 4)
      ORDER BY query_state, provider, sample_year
    """, qc_dir / "temporal_coverage.csv")

    counts["unknown_method_examples"] = write_csv_from_query(conn, """
      SELECT provider, query_state, analytical_method_id, analytical_method_context,
             analytical_method_name, unit_raw, COUNT(*) AS n_results
      FROM results
      WHERE method_family='unknown'
      GROUP BY provider, query_state, analytical_method_id, analytical_method_context,
               analytical_method_name, unit_raw
      ORDER BY n_results DESC, provider, query_state
    """, qc_dir / "unknown_method_examples.csv")

    counts["unit_status_profiles"] = write_csv_from_query(conn, """
      SELECT provider, query_state, unit_raw, unit_normalization_status,
             enumeration_basis, measurement_class, COUNT(*) AS n_results
      FROM results
      GROUP BY provider, query_state, unit_raw, unit_normalization_status,
               enumeration_basis, measurement_class
      ORDER BY n_results DESC, provider, query_state
    """, qc_dir / "unit_normalization_counts.csv")

    counts["detection_limit_profiles"] = write_csv_from_query(conn, """
      SELECT provider, query_state, detection_limit_type, detection_limit_unit,
             detection_limit_normalization_status, n_detection_limits,
             COUNT(*) AS n_results
      FROM results
      GROUP BY provider, query_state, detection_limit_type, detection_limit_unit,
               detection_limit_normalization_status, n_detection_limits
      ORDER BY n_results DESC, provider, query_state
    """, qc_dir / "detection_limit_profile_counts.csv")

    reason_counts: Counter[str] = Counter()
    for row in conn.execute("SELECT exclusion_reasons FROM results"):
        reasons = [x for x in str(row[0] or "").split(";") if x]
        if not reasons:
            reason_counts["<none>"] += 1
        else:
            reason_counts.update(reasons)
    exclusion_path = qc_dir / "exclusion_reason_counts.csv"
    with exclusion_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["exclusion_reason", "n_results"])
        for reason, count in reason_counts.most_common():
            writer.writerow([reason, count])
    counts["exclusion_reasons"] = len(reason_counts)
    return counts


def write_qc(conn: sqlite3.Connection, output_dir: Path, manifest_rows: Sequence[Mapping[str, str]], processing_stats: Mapping[str, int], table_counts: Mapping[str, int], station_updates: int, schema_stats: Mapping[str, int], additional_qc_counts: Mapping[str, int]) -> dict[str, Any]:
    qc_dir = output_dir / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)
    n = int(query_scalar(conn, "SELECT COUNT(*) FROM results") or 0)
    summary: dict[str, Any] = {
        "generated_at_utc": utc_now(),
        "extractor_version": VERSION,
        "processing": dict(processing_stats),
        "clean_table_rows": dict(table_counts),
        "station_metadata_enriched_result_rows": station_updates,
        "schema_inventory": dict(schema_stats),
        "additional_qc_table_rows": dict(additional_qc_counts),
        "manifest": {
            "requests_total": len(manifest_rows),
            "requests_successful": sum(r.get("status") == "success" for r in manifest_rows),
            "requests_failed": sum(r.get("status") == "failed" for r in manifest_rows),
            "result_files_successful": sum(r.get("status") == "success" and r.get("record_type") in {"result", "result_direct"} for r in manifest_rows),
        },
        "result_counts": {
            "unique_results": n,
            "determinate_detection_labels": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE label_detected IS NOT NULL") or 0),
            "detected_results": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE label_detected=1") or 0),
            "nondetect_results": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE label_detected=0") or 0),
            "linear_count_per_100ml": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE value_per_100ml IS NOT NULL") or 0),
            "valid_coordinates": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE coordinate_valid=1") or 0),
            "valid_dates": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE date_valid=1") or 0),
            "sample_time_present": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE sample_time IS NOT NULL AND sample_time<>''") or 0),
            "surface_water_candidates": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_surface_water_candidate=1") or 0),
            "agricultural_water_candidates": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_agricultural_water_candidate=1") or 0),
            "quality_control_samples": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_quality_control_sample=1") or 0),
            "duplicate_or_replicate_samples": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_duplicate_sample=1") or 0),
            "statistical_summaries": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_statistical_summary=1") or 0),
            "invalid_or_rejected_results": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE is_invalid_result_status=1") or 0),
            "primary_detection_results": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE include_primary_detection=1") or 0),
            "primary_quantitative_results": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE include_primary_quantitative=1") or 0),
            "label_conflicts": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE label_conflict=1") or 0),
            "value_conflicts": int(query_scalar(conn, "SELECT COUNT(*) FROM results WHERE value_conflict=1") or 0),
        },
        "top_values": {
            "source_systems": top_values(conn, "source_system"),
            "providers": top_values(conn, "provider"),
            "states": top_values(conn, "query_state"),
            "temporal_precision": top_values(conn, "temporal_precision"),
            "site_types": top_values(conn, "site_type"),
            "waterbody_classes": top_values(conn, "waterbody_class"),
            "units": top_values(conn, "unit_raw"),
            "unit_normalization_status": top_values(conn, "unit_normalization_status"),
            "methods": top_values(conn, "method_family"),
            "enumeration_bases": top_values(conn, "enumeration_basis"),
            "result_statuses": top_values(conn, "result_status"),
            "label_rules": top_values(conn, "label_rule"),
            "detection_conditions": top_values(conn, "result_detection_condition"),
            "exclusion_reasons": top_values(conn, "exclusion_reasons"),
        },
    }
    for key, value in list(summary["result_counts"].items()):
        if key != "unique_results" and n:
            summary["result_counts"][f"{key}_pct"] = round(100.0 * value / n, 4)
    with (qc_dir / "qc_summary.json").open("w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, sort_keys=True)

    with (qc_dir / "qc_metrics.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["metric", "value"])
        for group, values in summary.items():
            if isinstance(values, dict) and group != "top_values":
                for key, value in values.items():
                    if not isinstance(value, (dict, list)):
                        writer.writerow([f"{group}.{key}", value])
    write_usgs_completeness_report(conn, output_dir, manifest_rows)
    return summary


def build_clean_data(config_path: Path, config: Mapping[str, Any]) -> Path:
    output_dir = resolve_output_dir(config_path, config)
    manifest_path = output_dir / "manifests" / "query_manifest.csv"
    manifest_rows = load_manifest(manifest_path)
    result_files = find_successful_files(output_dir, manifest_rows, {"result", "result_direct"})
    if not result_files:
        raise RuntimeError(
            "No successful WQP or direct USGS result files are available. Run the fetch command first, "
            "or place downloaded result CSVs at the manifest paths and mark them successful."
        )
    db_path = output_dir / "intermediate" / "ecoli.sqlite"
    conn = init_database(db_path)
    try:
        processing_stats = process_result_files(conn, result_files)
        station_files = find_successful_files(output_dir, manifest_rows, {"station"})
        station_meta = load_station_metadata(station_files) if station_files else {}
        station_updates = enrich_results_from_stations(conn, station_meta) if station_meta else 0
        table_counts = export_clean_tables(conn, output_dir)
        schema_stats = write_schema_inventory(output_dir, manifest_rows)
        additional_qc_counts = write_additional_qc_tables(conn, output_dir)
        write_qc(conn, output_dir, manifest_rows, processing_stats, table_counts, station_updates, schema_stats, additional_qc_counts)
    finally:
        conn.close()
    write_citation_file(output_dir, manifest_rows, config)
    print(f"Analysis-ready tables written to {output_dir / 'clean'}")
    return output_dir


def write_citation_file(output_dir: Path, manifest_rows: Sequence[Mapping[str, str]], config: Mapping[str, Any]) -> None:
    path = output_dir / "CITATION.txt"
    if bool(config.get("synthetic_demo", False)):
        with path.open("w", encoding="utf-8") as fh:
            fh.write("SYNTHETIC DEMONSTRATION - NOT ENVIRONMENTAL DATA\n")
            fh.write("=================================================\n\n")
            fh.write("These rows were generated from tests/fixtures/wqx3_sample.csv solely to test the extractor.\n")
            fh.write("Do not cite them as EPA, USGS, WQP, or real environmental observations.\n")
        return

    successful_urls = [r["url"] for r in manifest_rows if r.get("status") == "success" and r.get("record_type") == "result"]
    with path.open("w", encoding="utf-8") as fh:
        fh.write("Recommended data citation\n=========================\n\n")
        fh.write("National Water Quality Monitoring Council. Water Quality Portal. Accessed on the dates recorded in query_manifest.csv. https://doi.org/10.5066/P9QRKUVJ\n\n")
        fh.write("For the USGS component, also cite:\n")
        fh.write("U.S. Geological Survey. USGS Water Data for the Nation: National Water Information System database. https://doi.org/10.5066/F7P55KJN\n\n")
        fh.write("Every exact retrieval URL is preserved in manifests/query_manifest.csv.\n")
        if successful_urls:
            fh.write(f"Successful result-query URLs recorded: {len(successful_urls)}\n")


def print_status(config_path: Path, config: Mapping[str, Any]) -> None:
    output_dir = resolve_output_dir(config_path, config)
    rows = load_manifest(output_dir / "manifests" / "query_manifest.csv")
    if not rows:
        print("No manifest found. Run plan.")
        return
    counts = Counter((r.get("source"), r.get("record_type"), r.get("status")) for r in rows)
    print(f"Output directory: {output_dir}")
    for key, value in sorted(counts.items()):
        print(f"{key[0]:14s} {key[1]:14s} {key[2]:10s} {value}")
    failed = [r for r in rows if r.get("status") == "failed"]
    if failed:
        print("\nFailed requests:")
        for row in failed[:20]:
            print(f"- {row['state']} {row['start_date']} {row['record_type']}: {row.get('error','')[:240]}")


def create_example_config(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(DEFAULT_CONFIG, fh, indent=2)


def run_self_test() -> None:
    import tempfile

    with tempfile.TemporaryDirectory(prefix="wqp_ecoli_test_") as tmp:
        root = Path(tmp)
        config_path = root / "config.json"
        config = dict(DEFAULT_CONFIG)
        config.update({
            "output_dir": "output",
            "states": ["CA"],
            "start_date": "2020-01-01",
            "end_date": "2020-12-31",
            "download_station_metadata": False,
            "verify_usgs_counts": False,
        })
        with config_path.open("w", encoding="utf-8") as fh:
            json.dump(config, fh)
        loaded = load_config(config_path)
        output_dir = resolve_output_dir(config_path, loaded)
        manifest_path = plan_requests(config_path, loaded)
        rows = load_manifest(manifest_path)
        result_row = next(r for r in rows if r["record_type"] == "result")
        raw_path = output_dir / result_row["local_path"]
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        fixture = Path(__file__).parent / "tests" / "fixtures" / "wqx3_sample.csv"
        shutil.copyfile(fixture, raw_path)
        write_manifest(manifest_path, rows)
        adopt_local_files(config_path, loaded)
        adopted_rows = load_manifest(manifest_path)
        assert adopted_rows[0]["status"] == "success"
        assert adopted_rows[0]["row_count"] == "6"
        build_clean_data(config_path, loaded)
        result_file = output_dir / "clean" / "ecoli_results_analysis_ready.csv"
        activity_file = output_dir / "clean" / "ecoli_activity_labels.csv"
        site_day_file = output_dir / "clean" / "ecoli_site_day_labels.csv"
        with result_file.open("r", encoding="utf-8", newline="") as fh:
            result_rows = list(csv.DictReader(fh))
        assert len(result_rows) == 5, f"Expected 5 unique results after duplicate collapse, got {len(result_rows)}"
        assert sum(r["label_detected"] == "1" for r in result_rows) == 3
        assert sum(r["label_detected"] == "0" for r in result_rows) == 2
        assert sum(r["include_primary_detection"] == "1" for r in result_rows) == 3
        assert sum(r["include_primary_quantitative"] == "1" for r in result_rows) == 2
        assert any(r["duplicate_count"] == "2" for r in result_rows)
        assert any(r["value_per_100ml"] == "120.0" and r["method_family"] == "enzyme_substrate_mpn" for r in result_rows)
        multi_limit = next(r for r in result_rows if r["result_id"] == "RES-001")
        assert multi_limit["n_detection_limits"] == "2"
        assert multi_limit["detection_limit_type"] == "Lower quantitation limit"
        assert '"slot":"A"' in multi_limit["detection_limits_json"] and '"slot":"B"' in multi_limit["detection_limits_json"]
        assert any(r["result_detection_condition"] == "Not Detected" and r["label_rule"] == "explicit_nondetect_text" for r in result_rows)
        assert any(r["is_quality_control_sample"] == "1" and r["include_primary_detection"] == "0" for r in result_rows)
        assert any(r["coordinate_valid"] == "0" and "missing_or_invalid_coordinate" in r["exclusion_reasons"] for r in result_rows)
        assert all(r["is_invalid_result_status"] == "0" for r in result_rows)
        assert detect_invalid_result_status("Rejected") == 1
        assert detect_invalid_result_status("Final") == 0
        assert derive_detection_label("1", 1.0, None, "U")[0] == 0
        assert derive_detection_label("1", 1.0, None, "<")[0] == 0
        assert parse_value_and_censor("1", None, ">")[2] == "right"
        assert detect_statistical_summary("Individual", "Instantaneous", "Actual", "Sample-Routine") == 0
        assert detect_statistical_summary("Geometric mean", None, "Actual", "Sample-Routine") == 1
        assert classify_waterbody("Estuary", "Coastal station")[1] == 0
        assert classify_waterbody("Aggregate surface-water-use", "State total")[1] == 0
        assert classify_waterbody("Diversion", "River diversion")[1] == 1
        assert activity_file.exists()
        with site_day_file.open("r", encoding="utf-8", newline="") as fh:
            site_day_rows = list(csv.DictReader(fh))
        assert any(r["is_agricultural_water_candidate"] == "1" and r["primary_label_detected"] == "1" for r in site_day_rows)
        assert any(r["n_primary_detection_results"] == "1" for r in site_day_rows)

        count_file = root / "count.csv"
        count_file.write_text("count,pageCount\n12,3\n", encoding="utf-8")
        assert parse_count_csv(count_file) == 12, "Count parser must not add pageCount"
        grouped_count_file = root / "grouped_count.csv"
        grouped_count_file.write_text("resultCount,group\n4,A\n6,B\n", encoding="utf-8")
        assert parse_count_csv(grouped_count_file) == 10
        print("Self-test passed")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Acquire and prepare current EPA/USGS Escherichia coli water-quality data.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=VERSION)
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="Write an example JSON configuration")
    init_p.add_argument("--config", type=Path, default=Path("config.json"))

    for name, help_text in [
        ("plan", "Create the exact official API query manifest without downloading"),
        ("fetch", "Download all missing/failed chunks from the official APIs"),
        ("retry", "Retry only requests currently marked failed"),
        ("adopt", "Validate/register raw CSVs manually placed at manifest paths"),
        ("build", "Create analysis-ready tables from successfully downloaded raw CSVs"),
        ("all", "Plan, download, and build in one command"),
        ("status", "Show request status counts and failures"),
    ]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", type=Path, required=True)

    sub.add_parser("self-test", help="Run normalization and aggregation tests using the included fixture")
    args = parser.parse_args(argv)

    try:
        if args.command == "init":
            create_example_config(args.config)
            print(f"Wrote {args.config}")
            return 0
        if args.command == "self-test":
            run_self_test()
            return 0

        config_path = args.config.resolve()
        config = load_config(config_path)
        if args.command == "plan":
            plan_requests(config_path, config)
        elif args.command == "fetch":
            fetch_requests(config_path, config)
        elif args.command == "retry":
            fetch_requests(config_path, config, only_failed=True)
        elif args.command == "adopt":
            adopt_local_files(config_path, config)
        elif args.command == "build":
            build_clean_data(config_path, config)
        elif args.command == "all":
            plan_requests(config_path, config)
            fetch_requests(config_path, config)
            build_clean_data(config_path, config)
        elif args.command == "status":
            print_status(config_path, config)
        return 0
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        if os.environ.get("WQP_ECOLI_DEBUG"):
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
