#!/usr/bin/env sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$ROOT"

PYTHON=${PYTHON:-python3}
"$PYTHON" --version
"$PYTHON" wqp_ecoli.py self-test
"$PYTHON" wqp_ecoli.py plan --config configs/leafy_greens_poc.json
"$PYTHON" wqp_ecoli.py fetch --config configs/leafy_greens_poc.json
"$PYTHON" wqp_ecoli.py status --config configs/leafy_greens_poc.json
"$PYTHON" wqp_ecoli.py build --config configs/leafy_greens_poc.json
"$PYTHON" examples/prepare_site_day_ml.py \
  --input data/leafy_greens_poc/clean/ecoli_site_day_labels.csv \
  --output data/leafy_greens_poc/clean/ecoli_site_day_ml.csv

printf '\nComplete. Primary ML table:\n  %s\n' "$ROOT/data/leafy_greens_poc/clean/ecoli_site_day_ml.csv"
printf 'QC summary:\n  %s\n' "$ROOT/data/leafy_greens_poc/qc/qc_summary.json"
