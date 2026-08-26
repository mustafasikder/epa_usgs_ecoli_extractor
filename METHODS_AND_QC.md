# Methods and Quality-Control Specification

## 1. Intended estimand

The extractor supports estimation of **reported E. coli detection or concentration in monitored inland surface-water settings conditional on the submitted sampling and laboratory process**.

It does not directly estimate:

- contamination of lettuce, spinach, or another crop;
- whether a monitoring site supplied irrigation water to a farm;
- prevalence at unsampled sites;
- the probability of pathogenic STEC or O157 from generic E. coli measurements;
- a causal effect of weather, land use, or a geospatial embedding.

A suitable initial ML estimand is:

> Probability that an eligible monitoring-site sampling activity reports E. coli detected on a given date under the recorded method and sampling program.

A second suitable estimand is a censored or hurdle-model outcome for linear E. coli counts per 100 mL.

## 2. Source endpoints and query scope

### Primary WQP result endpoint

```text
https://www.waterqualitydata.us/wqx3/Result/search
```

Default filters:

```text
sampleMedia=Water
characteristicName=Escherichia coli
providers=NWIS
providers=STORET
dataProfile=fullPhysChem
mimeType=csv
```

Spatial and temporal filters are state FIPS plus an inclusive date range. The included configurations use one-year chunks.

### WQP station endpoint

```text
https://www.waterqualitydata.us/wqx3/Station/search
```

Station files are queried with the same state, date, medium, characteristic, and provider filters. They are used to fill station metadata that are missing from result rows.

### Direct USGS Samples API

Count endpoint:

```text
https://api.waterdata.usgs.gov/samples-data/results/count
```

Optional result endpoint:

```text
https://api.waterdata.usgs.gov/samples-data/results/fullphyschem
```

The USGS count is compared with the number of unique NWIS-provider result records recovered through WQP for the same state and date chunk. Differences are diagnostic rather than automatically corrected because source profiles, identifiers, update timing, and duplicate semantics can differ.

## 3. Why the current WQX 3.0 endpoints are used

The legacy WQP/WQX 2.x pathway stopped receiving newly added USGS records after March 11, 2024. The acquisition layer therefore uses WQX 3.0 and treats the direct USGS Samples API as the reference check for current USGS coverage.

WQX 3.0 remains under modernization. All original files, response headers, hashes, and query URLs are retained, and the normalizer recognizes multiple current and legacy header aliases.

## 4. Acquisition controls

### Chunking

Requests are divided by state and calendar-year interval. This:

- limits memory and disk pressure per response;
- makes retries granular;
- makes completeness problems easier to isolate;
- creates reproducible temporal partitions;
- avoids a single national request whose failure would invalidate the entire acquisition.

### Retries

The downloader applies exponential backoff for network errors and retryable HTTP statuses, including 408, 425, 429, 500, 502, 503, and 504. A `Retry-After` header is honored when numeric.

### Validation before success is recorded

A response is marked successful only after:

- it is written to a temporary partial file;
- it is not recognized as an HTML or JSON error response;
- it contains a plausible result/station CSV header for that record type;
- all rows can be iterated as CSV;
- the final raw file is atomically placed at the manifest path;
- byte count, SHA-256, content type, row count, headers, and retrieval time are recorded.

### Resumption

Successful files are skipped unless `overwrite` is enabled. Failed chunks can be retried with the `retry` command. A manifest entry previously marked successful is reset to planned if its local file is missing.

## 5. Canonical field mapping

WQP WQX 3.0 uses names such as:

```text
Activity_ActivityIdentifier
Activity_Media
Location_Identifier
Location_Latitude
Location_Longitude
Result_MeasureIdentifier
Result_ResultDetectionCondition
Result_Measure
Result_MeasureUnit
Result_MeasureQualifierCode
DetectionLimit_TypeA
DetectionLimit_MeasureA
DetectionLimit_MeasureUnitA
ResultAnalyticalMethod_Identifier
```

The extractor maps normalized headers to canonical fields while retaining the submitted content. Header comparison ignores spaces, punctuation, slashes, underscores, and capitalization.

The raw file and row number for the first retained version of each result are preserved. The exact original raw CSV remains the authority for fields not included in the canonical table.

## 6. Observation identifiers and duplicate collapse

### Result key

When a submitted result identifier is available, the canonical result key is a hash of:

```text
provider | organization_id | result_id
```

When no result identifier exists, a composite fallback uses source, organization, site, activity, date/time, characteristic, method, raw value, and unit.

### Activity key

When an activity identifier is available, the activity key is a hash of:

```text
provider | organization_id | activity_id
```

Otherwise, it uses provider, organization, site, date, and time.

### Duplicate merge rules

Rows sharing an observation key are collapsed. The combined row records:

- `duplicate_count`;
- all distinct raw-file paths;
- the most complete nonmissing metadata;
- a label conflict flag if duplicates disagree on detection;
- a value conflict flag if normalized quantitative values disagree;
- every distinct populated detection-limit slot, plus a selected highest-priority flat-column limit.

Conflicting duplicate labels are made indeterminate and excluded from the primary detection outcome. Conflicting quantitative values are excluded from the primary quantitative outcome.

Rows that merely contain words such as duplicate, replicate, or split sample in activity/method/comment metadata are flagged separately. They are excluded from the conservative primary outcome to reduce pseudo-replication, even when they have distinct submitted result identifiers.

## 7. Spatial fields and scope

### Coordinates

Latitude and longitude are parsed as decimal numbers and considered valid only inside the global geographic range. They describe the monitoring location unless the source explicitly states otherwise. The output sets:

```text
coordinate_scope = monitoring_location_coordinate_not_sample_point
```

This prevents accidental interpretation as an exact grab-sample or farm-field coordinate.

### Station enrichment

If a result row lacks station attributes, a matching WQP station row can supply:

- location name and type;
- coordinates and datum;
- horizontal accuracy and collection method;
- state/county/country;
- hydrologic unit;
- waterbody and agricultural-candidate classification.

Matching first uses provider + organization + monitoring-location ID. A provider + monitoring-location fallback is accepted only when it produces one unique candidate.

### Waterbody classification

A conservative text classifier uses monitoring-location type and name.

Primary inland candidates include terms such as:

```text
stream, river, creek, brook, arroyo, slough, canal, ditch, drain,
lake, reservoir, impoundment, pond, surface water, spring
```

Excluded classes include:

```text
groundwater/well/aquifer
wastewater/sewage/effluent/outfall/treatment plant
finished/drinking/distribution/tap water
ocean/marine/coastal/beach/estuary/bay/harbor/tidal
unknown site type without an inland cue
```

`is_agricultural_water_candidate` requires an additional textual cue:

```text
canal, ditch, drain, irrigation, agricultural, farm, tailwater, return flow
```

This flag is a screening aid only. Its sensitivity is intentionally limited, and its specificity is not sufficient to establish irrigation use.

## 8. Temporal fields

The extractor retains:

- ISO sample date;
- submitted sample time;
- submitted time-zone code;
- a combined text representation;
- temporal precision: `datetime`, `date_only`, or `unknown`.

The time-zone code is not silently converted to UTC because historical submissions can use abbreviations whose daylight-saving interpretation is ambiguous. For daily raster joins, use `sample_date`. For hourly joins, audit time zone and daylight-saving semantics by program/site before conversion.

Date-chunk fields record the query range but are not substitutes for the sample date.

## 9. Detection-label derivation

The binary label represents the submitted analytical finding under its method and reporting limit.

Rules are applied in this order:

| Condition | Label | `label_rule` |
|---|---:|---|
| Explicit not detected, nondetect, absent, negative, below detection, or similar text | 0 | `explicit_nondetect_text` |
| Explicit detected, present, or positive text, without a negating phrase | 1 | `explicit_detect_text` |
| Raw value begins with `<` and contains a number | 0 | `left_censored_numeric` |
| Numeric value > 0 | 1 | `positive_numeric_measure` |
| Numeric value = 0 | 0 | `zero_numeric_measure` |
| No determinate rule | missing | `indeterminate` |

A label of 0 means not detected/reported under the submitted procedure. It is not proof that no organisms were present.

### Censoring

- `<`, nondetect, and below-detection language -> left-censored;
- `>`, above-upper-limit, too-numerous-to-count, TNTC/TNC -> right-censored;
- other records -> uncensored unless a qualifier indicates otherwise.

Right-censored records are excluded from the simple primary quantitative outcome because the printed number is a lower bound. They can be retained in a custom interval-censored model.

## 10. Quantitative normalization

The parser extracts the first finite numeric token from the raw measure. It then recognizes linear count units and converts to counts per 100 mL:

| Submitted basis | Conversion |
|---|---:|
| count/100 mL | multiply by 1 |
| count/mL | multiply by 100 |
| count/L | divide by 10 |

The enumeration basis is retained separately:

- MPN;
- CFU;
- colonies;
- generic count;
- unknown.

The extractor does not convert:

- logarithmic units;
- genomic copies;
- mass/volume units;
- percent/proportion units;
- qualitative-only presence/absence;
- unrecognized denominators.

MPN and CFU are both linear counts after denominator normalization, but they arise from different estimators and laboratory procedures. They should not be assumed measurement-equivalent. Recommended analyses include method family as a predictor/stratum and report method-specific sensitivity analyses.

## 11. Detection limits

Current WQX 3.0 full physical/chemical files can expose more than one detection or quantitation threshold for a result. The extractor recognizes the populated `DetectionLimit_*A` and `DetectionLimit_*B` slots and preserves every distinct slot in `detection_limits_json`. `n_detection_limits` gives the number retained.

For convenient tabular use, one limit is also projected into:

```text
detection_limit_type
detection_limit_value
detection_limit_unit
detection_limit_per_100ml
detection_limit_normalization_status
detection_limit_comment
```

The selected flat-column limit uses this pragmatic ordering:

1. method detection level/limit;
2. lower quantitation limit;
3. reporting limit;
4. estimated detection level;
5. generic detection limit;
6. missing/unrecognized.

Within a tied type, a limit with a recognized per-100-mL normalization is preferred, followed by a nonmissing numeric value. Exact duplicate limit records are collapsed during source/result de-duplication, but conceptually different thresholds remain in the JSON array. This ordering is an engineering convenience, not a claim that detection, reporting, and quantitation limits are interchangeable. Censored or measurement-error models should inspect the full JSON array and the laboratory/method metadata rather than relying only on the selected flat columns.

For concentration modeling, use an interval- or left-censored likelihood where possible. Avoid replacing all nondetects with zero, LOD/2, or a universal constant when limits differ by method or program.

## 12. Method classification

The broad `method_family` is derived from analytical method ID/name and unit text:

| Family | Typical cues |
|---|---|
| `molecular` | PCR, qPCR, DNA, molecular |
| `enzyme_substrate_mpn` | Colilert, Colisure, IDEXX, defined/enzyme substrate |
| `membrane_filtration_cfu` | membrane filtration, mTEC, modified mTEC, EPA 1603, SM 9222 |
| `mpn_other` | most probable number, multiple tube, MPN, SM 9223 |
| `culture_other` | culture, plate count, colony |
| `unknown` | no recognized cue |

The original method fields remain available and should be used for detailed harmonization.

## 13. Quality-control exclusions

### Blank/control samples

A result is flagged as quality control when activity, collection-method, or comment text identifies examples such as:

- field/trip/equipment/method/laboratory/reagent blank;
- equipment rinse;
- negative or positive control;
- quality-control sample;
- matrix spike.

These are excluded from primary labels.

### Duplicate/replicate samples

Text indicating duplicate, replicate, split sample, or similar is flagged. These are excluded from conservative primary labels to limit dependence and sampling-design heterogeneity. They remain in the result table for custom analyses.

### Statistical summaries

Rows are excluded when statistical base, time basis, value type, or activity type identifies a geometric/arithmetic mean, median, average, aggregate, monthly/annual summary, or a nonempty submitted statistical/time basis.

### Invalid result status

Statuses explicitly containing rejected, invalid, canceled/cancelled, withdrawn, void, failed QC, or failed quality control are excluded.

### Primary detection eligibility

`include_primary_detection = 1` requires all of:

```text
coordinate_valid == 1
date_valid == 1
activity medium contains water
is_surface_water_candidate == 1
is_quality_control_sample == 0
is_duplicate_sample == 0
is_statistical_summary == 0
is_invalid_result_status == 0
label_detected is determinate
```

### Primary quantitative eligibility

`include_primary_quantitative = 1` requires the common conditions above plus:

```text
value_per_100ml is available
censor_direction is not right
```

A left-censored row can have a parsed printed threshold, but the primary quantitative field is generally missing when the raw result itself has no numeric measure. Review result-level censoring before fitting quantitative models.

## 14. Aggregation

### Result table

One canonical row per unique result identifier/composite key.

### Activity table

One row per canonical sampling activity. It reports:

- counts of result records and determinate labels;
- any-detected label across all rows;
- min/mean/max normalized values;
- methods and units represented;
- any QA, replicate, summary, or invalid-status flag;
- conservative primary label and primary maximum.

The primary label is positive if any eligible result in the activity is positive, otherwise negative if an eligible negative is present, otherwise missing.

### Site-day table

One row per:

```text
provider | organization | monitoring location | sample date
```

This is the recommended starting unit for daily environmental-covariate models. It prevents repeated methods or activities on a site-date from being treated as independent field-days.

The primary label uses the same any-positive logic over eligible result rows. The quantitative summary uses the maximum eligible normalized value. Maximum is conservative for hazard ranking but may be affected by method heterogeneity; alternative aggregation can be performed from the result table.

### Site table

One row per provider-organization-monitoring-location identifier, with station coordinates, first/last sample date, number of result records, activities, sample days, detections, and primary-label availability.

## 15. USGS completeness comparison

For each state-year chunk, `qc/usgs_count_comparison.csv` compares:

- count returned by the direct USGS Samples API;
- unique WQP results classified as provider NWIS in the canonical database.

Interpretation:

- exact match: expected after equivalent filters/profile semantics;
- within 1%: inspect duplicates, update timing, and source-profile semantics;
- material mismatch: inspect failed chunks, query filters, WQP request IDs, provider mapping, and duplicate identifiers.

The comparison is not a substitute for validating WQX/EPA-state-agency completeness, because the direct USGS endpoint covers only USGS data.

## 16. QC reports to review before modeling

Review at minimum:

1. `manifests/query_manifest.csv`
   - no failed result chunks;
   - plausible file sizes and row counts;
   - hashes present;
   - WQP request IDs present where returned.
2. `qc/qc_summary.json`
   - coordinate/date completeness;
   - determinate-label fraction;
   - unit-normalization fraction;
   - QA and summary fractions;
   - provider/state/method/site-type distributions.
3. `qc/usgs_count_comparison.csv`
   - chunk-specific USGS discrepancies.
4. `clean/ecoli_results_analysis_ready.csv`
   - top exclusion reasons;
   - unknown methods and units;
   - outlier concentrations;
   - coordinate anomalies;
   - duplicate/conflict flags.

## 17. Recommended ML cohort construction

A conservative daily cohort can begin with:

```text
source table: ecoli_site_day_labels.csv
filter: include_primary_detection == 1
outcome: primary_label_detected
```

Then spatially constrain or annotate the cohort using:

- agricultural land cover/crop maps for the sampling year;
- distance or hydrologic connectivity to leafy-green production;
- irrigation districts and canal networks;
- upstream catchment land use and animal agriculture;
- wastewater discharges and urban land use;
- monitoring-program/provider indicators.

Do not filter solely on `is_agricultural_water_candidate`; use it as one feature or high-precision subset.

## 18. Split strategy

Random row splits are inappropriate because measurements repeat at sites and nearby stations share watersheds and monitoring programs.

Recommended evaluations:

- grouped cross-validation by monitoring site;
- blocked cross-validation by HUC8 or spatial clusters;
- forward-year validation;
- leave-state/production-region-out transfer;
- provider/program-held-out sensitivity analysis;
- a combined spatial-temporal holdout.

Perform imputation, scaling, embedding compression, feature selection, and hyperparameter tuning inside training folds only.

## 19. Covariate timing

For a predictive model scored on the sample date, all dynamic covariates must be available by that date. Candidate windows include:

- same day/previous 24 hours;
- previous 2-3 days;
- previous 4-7 days;
- previous 8-14 days;
- previous 15-30 days.

Do not use weather after sampling unless explicitly modeling retrospective association rather than prospective risk.

Static geospatial embeddings should be evaluated as incremental predictors beyond:

- latitude/longitude or ecoregion;
- explicit climate normals;
- soil, elevation, slope, and hydrology;
- land cover and crop context;
- provider and monitoring-program variables.

## 20. Known limitations

- Sampling is opportunistic/programmatic rather than a probability sample of U.S. agricultural waters.
- Monitoring effort is spatially and temporally uneven.
- Methods, detection limits, units, and sample fractions vary.
- Site coordinates can be generalized or represent long-term station locations rather than exact sample points.
- Time of day and time-zone metadata are incomplete.
- Surface-water stations may be unrelated to irrigation.
- Nearby farms can use groundwater or another water source.
- Generic E. coli is not interchangeable with STEC/O157.
- Observed detections reflect contamination, sampling, analytical detection, and reporting processes.
- A high-performing spatial embedding may learn monitoring-program geography rather than microbial ecology.

## 21. Release checklist

Before publishing or sharing a derived ML dataset:

- freeze the configuration and code version;
- archive raw files and manifests;
- record the extraction date;
- resolve or document all failed chunks;
- report counts before and after every cohort filter;
- report unit/method/detection-limit distributions;
- report spatial and temporal coverage;
- retain provider/organization identifiers for grouped validation;
- document crop/catchment linkage assumptions;
- distinguish detection, concentration, and threshold-exceedance outcomes;
- state that nondetect means nondetection under the submitted method;
- cite WQP and USGS with access dates and exact URLs.
