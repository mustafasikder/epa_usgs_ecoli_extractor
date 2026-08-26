# Delivery note: live EPA/USGS data acquisition

## What is included

- A standard-library Python extractor for current WQP WQX 3.0 result and station endpoints.
- A current USGS Samples API count check and optional direct-USGS result path.
- Fixed configurations for California, a four-state leafy-green-region proof of concept, and the United States.
- Exact pre-generated URL manifests for every planned state-year request.
- Raw-file hashing, request receipts, schema inventory, duplicate/conflict handling, censoring metadata, unit normalization, site-day aggregation, and QC reports.
- A synthetic end-to-end output solely for inspecting schemas and testing downstream code.

## What is not included

No live EPA, USGS, WQP, or state-agency observation payload is included. The build environment used for this delivery could not establish outbound network connections. The official service definitions and transition status were verified through current public documentation, but the CSV payloads could not be downloaded into this sandbox.

## Recommended live acquisition

From this directory:

```bash
python wqp_ecoli.py self-test
python wqp_ecoli.py plan --config configs/leafy_greens_poc.json
python wqp_ecoli.py fetch --config configs/leafy_greens_poc.json
python wqp_ecoli.py status --config configs/leafy_greens_poc.json
python wqp_ecoli.py build --config configs/leafy_greens_poc.json
python examples/prepare_site_day_ml.py \
  --input data/leafy_greens_poc/clean/ecoli_site_day_labels.csv \
  --output data/leafy_greens_poc/clean/ecoli_site_day_ml.csv
```

Use `retry` for failed chunks. Use `adopt` when CSV files were downloaded through a browser or another networked machine and copied to the manifest paths.

## Primary model table

`data/leafy_greens_poc/clean/ecoli_site_day_labels.csv`

Conservative detection cohort:

```text
include_primary_detection == 1
target = primary_label_detected
```

This is an observed water-sample detection/nondetection target. It is not a direct leafy-green contamination label, and monitoring-station coordinates are not farm-field coordinates.

## Official service references

- WQP WQX 3.0 web-services guide: https://www.waterqualitydata.us/beta/webservices_documentation/
- WQP WQX 3.0 interface: https://www.waterqualitydata.us/beta/
- USGS Water Data APIs: https://api.waterdata.usgs.gov/
- USGS Samples API documentation: https://api.waterdata.usgs.gov/samples-data/docs
- USGS discrete-data transition status: https://water.code-pages.usgs.gov/dataRetrieval/articles/Status.html
