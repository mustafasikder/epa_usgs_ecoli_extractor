# EPA/USGS E. coli Water-Quality Extractor

A reproducible acquisition and cleaning bundle for **Escherichia coli measurements in U.S. water samples** from the EPA/USGS Water Quality Portal (WQP), with a direct USGS Samples API completeness check.

The bundle is designed for spatiotemporal machine-learning work in agricultural and leafy-green production landscapes. It preserves raw records and provenance, then creates result-level, sampling-activity-level, site-day-level, and monitoring-site tables.

## Delivery status

This package contains the complete extractor, fixed query configurations, pre-generated exact request manifests, schema/QC documentation, and a synthetic end-to-end demonstration. **It does not contain downloaded live EPA/USGS observations.** The execution environment used to assemble this delivery had no outbound network access, so the official endpoints could be verified in documentation but their CSV payloads could not be transferred into the artifact. Run the commands below on any machine with internet access to retrieve the live records directly from EPA/USGS; no credentials are required for WQP.

The recommended first live run is the four-state `leafy_greens_poc` configuration. It covers California, Arizona, Colorado, and Texas and writes all raw payloads, hashes, exact URLs, and analysis-ready tables under `data/leafy_greens_poc/`.

## What this does

The extractor:

- queries the current WQP **WQX 3.0** result and station endpoints;
- requests the controlled characteristic `Escherichia coli` and sample medium `Water`;
- chunks downloads by state and year so failed requests can be resumed;
- retrieves both NWIS/USGS and WQX/EPA-state-agency records through WQP;
- optionally downloads direct USGS Samples API results;
- queries the direct USGS Samples API count endpoint to check the NWIS portion;
- retains every raw CSV, exact URL, response header, row count, SHA-256 hash, and WQP request ID;
- recognizes current WQX 3.0 and common legacy field names;
- parses dates, times, coordinates, methods, detection conditions, qualifiers, and all populated WQX 3.0 A/B detection-limit slots;
- normalizes recognized linear MPN/CFU/count units to a per-100-mL basis;
- separates environmental samples from blanks, controls, replicates, summaries, and explicitly rejected results;
- collapses exact duplicate result identifiers while recording conflicts;
- exports analysis-ready CSV files and a SQLite database;
- never labels an unsampled location as a negative.

## What this does not do

These are **water-monitoring observations**, not direct lettuce or spinach samples. A monitoring-location coordinate is the station location, not a farm field or an exact grab-sample point. The data can support models of environmental fecal-contamination pressure, but not a calibrated probability that a crop is contaminated.

The field `is_agricultural_water_candidate` is a conservative text/site-type heuristic based on terms such as canal, ditch, drain, irrigation, farm, tailwater, and return flow. It is not proof that the water was used for irrigation. For a defensible agricultural subset, spatially overlay sites with crop maps, watersheds, irrigation districts, canal networks, and upstream land use.

## Requirements

- Python 3.10 or newer
- Internet access to `waterqualitydata.us` and `api.waterdata.usgs.gov`
- No third-party Python packages are required

## Quick start

Run commands from this directory.

### 1. Verify the parser and aggregation logic

```bash
python wqp_ecoli.py self-test
```

The test uses the included synthetic fixture. It does not contact EPA or USGS.

### 2. Inspect the exact requests before downloading

```bash
python wqp_ecoli.py plan --config configs/california_smoke_test.json
```

The exact URLs are written to:

```text
data/california_smoke_test/manifests/query_manifest.csv
```

### 3. Run the small California acquisition

```bash
python wqp_ecoli.py all --config configs/california_smoke_test.json
```

Or run the stages separately:

```bash
python wqp_ecoli.py fetch --config configs/california_smoke_test.json
python wqp_ecoli.py status --config configs/california_smoke_test.json
python wqp_ecoli.py build --config configs/california_smoke_test.json
```

Failed chunks can be retried without restarting successful downloads:

```bash
python wqp_ecoli.py retry --config configs/california_smoke_test.json
```

If an institutional firewall permits browser downloads but blocks Python, place each downloaded CSV at the `local_path` recorded in the manifest and register it with:

```bash
python wqp_ecoli.py adopt --config configs/california_smoke_test.json
python wqp_ecoli.py build --config configs/california_smoke_test.json
```

The `adopt` command validates the header, counts rows, computes SHA-256, creates a provenance sidecar, and refuses invalid HTML/error payloads.

### 4. Run the leafy-green-region proof-of-concept extract

This configuration covers California, Arizona, Colorado, and Texas from January 1, 2010 through August 26, 2026:

```bash
python wqp_ecoli.py all --config configs/leafy_greens_poc.json
```

On Windows PowerShell, the included runner performs the self-test, download, build, and ML-table preparation:

```powershell
.\run_leafy_greens_poc.ps1
```

On macOS/Linux:

```bash
./run_leafy_greens_poc.sh
```

It creates 204 planned requests: yearly WQP result files, yearly WQP station files, and yearly direct-USGS count checks for four states.

### 5. Run a national extract only after the regional workflow is stable

```bash
python wqp_ecoli.py plan --config configs/us_national_2010_present.json
python wqp_ecoli.py fetch --config configs/us_national_2010_present.json
python wqp_ecoli.py build --config configs/us_national_2010_present.json
```

The national configuration creates 2,856 planned requests across states and territories. It can require substantial disk space and many API calls. Inspect the manifest and start with the four-state proof of concept.

## Optional USGS API key

The direct USGS Samples API can be used without a key, but an API key may permit a higher request rate. The extractor reads either environment variable below:

### macOS/Linux

```bash
export USGS_API_KEY="your-key"
```

### Windows PowerShell

```powershell
$env:USGS_API_KEY = "your-key"
```

The key is sent only to `api.waterdata.usgs.gov`; it is not written to manifests or output files.

## Configurations included

| Configuration | Scope | Intended use |
|---|---|---|
| `configs/california_smoke_test.json` | California, calendar year 2024 | Small live test of WQP, station metadata, direct-USGS count, and optional direct-USGS result retrieval |
| `configs/leafy_greens_poc.json` | CA, AZ, CO, TX, 2010-01-01 to 2026-08-26 | Recommended first ML label extract |
| `configs/us_national_2010_present.json` | All U.S. states and territories, 2010-01-01 to 2026-08-26 | National expansion after regional QC |

Dates are fixed in the JSON files for reproducibility. Update `end_date` deliberately when refreshing the extract.

## Output structure

Each configured output directory contains:

```text
raw/
  wqp_wqx3/results/       Raw WQP result CSVs by state and date chunk
  wqp_wqx3/stations/      Raw WQP station CSVs by state and date chunk
  usgs_samples/counts/    Direct-USGS count responses
  usgs_samples/results/   Optional direct-USGS result CSVs
manifests/
  query_manifest.csv      Exact requests, status, hashes, row counts, errors
  query_summary.json      Query scope and request counts
intermediate/
  ecoli.sqlite            Canonical result table with indexes
clean/
  ecoli_results_analysis_ready.csv
  ecoli_activity_labels.csv
  ecoli_site_day_labels.csv
  ecoli_sites.csv
qc/
  qc_summary.json
  qc_metrics.csv
  usgs_count_comparison.csv
  raw_schema_inventory.csv
  method_unit_profile_counts.csv
  site_type_profile_counts.csv
  temporal_coverage.csv
  unit_normalization_counts.csv
  detection_limit_profile_counts.csv
  unknown_method_examples.csv
  exclusion_reason_counts.csv
CITATION.txt
```

Every successful download also gets a `.headers.json` sidecar containing response headers and the raw CSV header.

## Which table should be used for ML?

### Recommended starting table: site-day labels

Use:

```text
clean/ecoli_site_day_labels.csv
```

A row is one provider-organization-monitoring-site-date combination. For the conservative detection task:

```text
include_primary_detection == 1
label = primary_label_detected
```

For a quantitative task:

```text
include_primary_quantitative == 1
outcome = primary_max_value_per_100ml
```

Quantitative values are not automatically interchangeable across MPN and CFU methods. Include `method_families`, inspect detection limits, and run method-stratified sensitivity analyses.

### Result-level table

Use `ecoli_results_analysis_ready.csv` when you need:

- exact method and unit fields;
- censoring and detection-limit metadata;
- QA/QC flags;
- sample time when available;
- duplicate/conflict provenance;
- custom aggregation rules.

### Activity-level table

Use `ecoli_activity_labels.csv` when the sampling activity is the appropriate unit. Multiple result records from the same submitted activity are aggregated using an any-detected rule, with separate conservative primary fields.

### Site table

Use `ecoli_sites.csv` for mapping, spatial joins, site-level blocking, and site-history summaries.

## Conservative primary-label rule

A result is eligible for `include_primary_detection == 1` only when it has:

- valid monitoring-site coordinates;
- a valid sample date;
- water as the activity medium;
- an inland surface-water or spring site classification;
- a determinate detection label;
- no detected blank/control flag;
- no duplicate/replicate flag;
- no statistical-summary flag;
- no explicitly invalid or rejected result status.

`is_agricultural_water_candidate` is intentionally **not** required. It should be combined with geospatial agricultural evidence rather than used as the sole inclusion criterion.

## Detection labels

The result-level label is derived in this order:

1. explicit nondetect/absent/negative text -> `0`;
2. explicit detected/present/positive text -> `1`;
3. a value beginning with `<` -> `0` under the submitted method/reporting limit;
4. a positive numeric result -> `1`;
5. numeric zero -> `0`;
6. otherwise -> indeterminate and excluded from the primary detection label.

This is a **reported detection/nondetection label**, not proof of true ecological absence.

## Unit normalization

Recognized linear count units are converted as follows:

- per 100 mL -> unchanged;
- per mL -> multiplied by 100;
- per liter -> divided by 10.

MPN, CFU, colony, and generic count bases are retained separately in `enumeration_basis`. Logarithmic, mass-based, genomic-copy, presence/absence-only, and unrecognized units are not coerced into counts per 100 mL.

## Recommended downstream spatial workflow

1. Start with `ecoli_site_day_labels.csv` and `include_primary_detection == 1`.
2. Build site-grouped and watershed-grouped train/validation splits before raster extraction.
3. Overlay monitoring sites with current and historical agricultural/crop masks.
4. Derive upstream catchments where possible; a point buffer alone may miss upstream sources.
5. Extract weather covariates using only dates on or before the sample date.
6. Keep static predictors such as soil, elevation, SatCLIP, and other spatial embeddings separate from dynamic lagged predictors.
7. Include method family, provider/organization, sample month, and sampling-program variables to reduce observation-process confounding.
8. Evaluate temporal forecasting and spatial transfer separately.
9. Do not create true-negative labels at unsampled sites.

## Direct USGS result option

`download_usgs_direct_results` is disabled in the production configurations and enabled only in the small California diagnostic configuration. WQP WQX 3.0 should already include current NWIS records. Enabling both sources can retrieve the same USGS result twice; the extractor collapses matching result identifiers, but identifiers that differ across representations may remain separate. Treat direct-USGS result ingestion as a diagnostic/fallback path and inspect `duplicate_count`, `label_conflict`, `value_conflict`, and `qc/usgs_count_comparison.csv`.

## WQP/USGS transition note

The legacy WQP WQX 2.x interface does not contain USGS additions after March 11, 2024. This bundle therefore uses the current WQX 3.0 endpoints and checks the USGS portion against the current USGS Samples API. WQX 3.0 is still being modernized, so the extractor retains raw files and supports multiple header aliases rather than assuming one immutable schema.

## Reproducibility and audit trail

For every planned request, `query_manifest.csv` records:

- exact URL;
- state and date window;
- local raw path;
- request status;
- HTTP status and content type;
- byte count and SHA-256;
- raw row count;
- WQP request ID when returned;
- retrieval timestamp;
- error message if a request failed.

Never delete the raw and manifest folders after creating an analytical release. Archive the code version, configuration JSON, full output directory, and a copy of `qc_summary.json` together.

## Synthetic example

`examples/synthetic_demo` contains a fully built demonstration using artificial records. It is useful for inspecting table formats and testing downstream code without network access. **It is not EPA/USGS observational data and must not be used scientifically.**

## Documentation

- `METHODS_AND_QC.md`: detailed label, censoring, de-duplication, and aggregation rules
- `DATA_DICTIONARY.csv`: field-level definitions for all four clean tables
- `QUICKSTART.txt`: minimal command sequence
- `LICENSE`: license for the extractor code

## Data citations

Use the generated `CITATION.txt` in each completed output directory. The principal citations are:

- National Water Quality Monitoring Council, Water Quality Portal, DOI: `10.5066/P9QRKUVJ`
- U.S. Geological Survey, USGS Water Data for the Nation/NWIS, DOI: `10.5066/F7P55KJN`

Also preserve the exact retrieval URLs and access timestamps in `query_manifest.csv`.
