#!/usr/bin/env python3
"""Create a conservative daily binary-label cohort from extractor output.

This helper uses only the Python standard library. It does not create synthetic
negatives and does not attach environmental covariates. The output retains one
row per eligible monitoring-site day and adds calendar features useful for
subsequent raster extraction and split construction.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from collections import Counter
from pathlib import Path
from typing import Optional, Sequence


def parse_date(value: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}") from exc


def as_int(value: str, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Filter ecoli_site_day_labels.csv into a conservative ML cohort."
    )
    parser.add_argument("--input", type=Path, required=True, help="Path to ecoli_site_day_labels.csv")
    parser.add_argument("--output", type=Path, required=True, help="Output cohort CSV")
    parser.add_argument("--states", default="", help="Optional comma-separated postal state codes")
    parser.add_argument("--start-date", default="", help="Optional inclusive YYYY-MM-DD")
    parser.add_argument("--end-date", default="", help="Optional inclusive YYYY-MM-DD")
    parser.add_argument(
        "--agricultural-candidates-only",
        action="store_true",
        help="Keep only text-classified agricultural-water candidates; this is not proof of irrigation use.",
    )
    parser.add_argument(
        "--minimum-primary-results",
        type=int,
        default=1,
        help="Minimum number of eligible primary result rows supporting a site-day label.",
    )
    args = parser.parse_args(argv)

    states = {x.strip().upper() for x in args.states.split(",") if x.strip()}
    start = parse_date(args.start_date, "start-date") if args.start_date else None
    end = parse_date(args.end_date, "end-date") if args.end_date else None
    if start and end and end < start:
        parser.error("--end-date must not precede --start-date")
    if args.minimum_primary_results < 1:
        parser.error("--minimum-primary-results must be at least 1")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    summary = Counter()
    state_counts = Counter()
    target_counts = Counter()

    with args.input.open("r", encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src)
        if reader.fieldnames is None:
            raise RuntimeError("Input CSV has no header")
        required = {
            "site_day_key", "latitude", "longitude", "sample_date", "state_code",
            "include_primary_detection", "primary_label_detected",
            "n_primary_detection_results", "is_agricultural_water_candidate",
        }
        missing = sorted(required - set(reader.fieldnames))
        if missing:
            raise RuntimeError(f"Input is missing required columns: {missing}")

        extra_fields = ["target_detected", "sample_year", "sample_month", "sample_day_of_year"]
        output_fields = list(reader.fieldnames) + [x for x in extra_fields if x not in reader.fieldnames]
        with args.output.open("w", encoding="utf-8", newline="") as dst:
            writer = csv.DictWriter(dst, fieldnames=output_fields)
            writer.writeheader()
            for row in reader:
                summary["input_rows"] += 1
                if as_int(row.get("include_primary_detection", "0")) != 1:
                    summary["excluded_no_primary_label"] += 1
                    continue
                target = row.get("primary_label_detected", "").strip()
                if target not in {"0", "1"}:
                    summary["excluded_indeterminate_target"] += 1
                    continue
                if as_int(row.get("n_primary_detection_results", "0")) < args.minimum_primary_results:
                    summary["excluded_too_few_primary_results"] += 1
                    continue
                if args.agricultural_candidates_only and as_int(row.get("is_agricultural_water_candidate", "0")) != 1:
                    summary["excluded_not_text_agricultural_candidate"] += 1
                    continue
                state = (row.get("state_code") or row.get("query_state") or "").strip().upper()
                if states and state not in states:
                    summary["excluded_state"] += 1
                    continue
                try:
                    date = dt.date.fromisoformat(row["sample_date"])
                except (TypeError, ValueError):
                    summary["excluded_invalid_date"] += 1
                    continue
                if start and date < start:
                    summary["excluded_before_start"] += 1
                    continue
                if end and date > end:
                    summary["excluded_after_end"] += 1
                    continue
                try:
                    lat = float(row["latitude"])
                    lon = float(row["longitude"])
                    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                        raise ValueError
                except (TypeError, ValueError):
                    summary["excluded_invalid_coordinate"] += 1
                    continue

                row["target_detected"] = target
                row["sample_year"] = str(date.year)
                row["sample_month"] = str(date.month)
                row["sample_day_of_year"] = str(date.timetuple().tm_yday)
                writer.writerow(row)
                summary["output_rows"] += 1
                state_counts[state or "<missing>"] += 1
                target_counts[target] += 1

    summary_path = args.output.with_suffix(args.output.suffix + ".summary.json")
    payload = {
        "input": str(args.input.resolve()),
        "output": str(args.output.resolve()),
        "filters": {
            "states": sorted(states),
            "start_date": args.start_date or None,
            "end_date": args.end_date or None,
            "agricultural_candidates_only": args.agricultural_candidates_only,
            "minimum_primary_results": args.minimum_primary_results,
        },
        "counts": dict(summary),
        "output_rows_by_state": dict(sorted(state_counts.items())),
        "output_target_counts": {
            "0_nondetected": target_counts.get("0", 0),
            "1_detected": target_counts.get("1", 0),
        },
        "interpretation": (
            "Rows are observed monitoring-site days with conservative reported detection/nondetection labels. "
            "They are not crop samples, irrigation-use confirmations, or labels for unsampled locations."
        ),
    }
    summary_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    print(f"Wrote {summary['output_rows']} rows to {args.output}")
    print(f"Summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
