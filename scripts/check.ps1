$ErrorActionPreference = "Stop"

& .\.venv\Scripts\python.exe -m pytest -v
$exitCode = $LASTEXITCODE
if ($exitCode -ne 0) {
    exit $exitCode
}

Write-Output "=== GIT STATUS & DIFF ==="
git status --short
git diff --name-only
