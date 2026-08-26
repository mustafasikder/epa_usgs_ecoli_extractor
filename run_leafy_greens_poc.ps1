$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Python = "python"
try {
    & $Python --version
} catch {
    throw "Python 3.10 or newer must be available as 'python'."
}

& $Python wqp_ecoli.py self-test
& $Python wqp_ecoli.py plan --config configs/leafy_greens_poc.json
& $Python wqp_ecoli.py fetch --config configs/leafy_greens_poc.json
& $Python wqp_ecoli.py status --config configs/leafy_greens_poc.json
& $Python wqp_ecoli.py build --config configs/leafy_greens_poc.json
& $Python examples/prepare_site_day_ml.py `
    --input data/leafy_greens_poc/clean/ecoli_site_day_labels.csv `
    --output data/leafy_greens_poc/clean/ecoli_site_day_ml.csv

Write-Host ""
Write-Host "Complete. Primary ML table:"
Write-Host "  $Root\data\leafy_greens_poc\clean\ecoli_site_day_ml.csv"
Write-Host "QC summary:"
Write-Host "  $Root\data\leafy_greens_poc\qc\qc_summary.json"
