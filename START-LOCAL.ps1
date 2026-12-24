
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "=== USDT MONITORING LOCAL START ==="

# Check Python
try {
    & py -3.12-64 --version
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.12 x64 not found."
    }
}
catch {
    throw "Install Python 3.12 64-bit with the Python Launcher."
}

# Create virtual environment if missing
$VenvPath = Join-Path $ProjectRoot ".venv"
$Python = Join-Path $VenvPath "Scripts\python.exe"

if (!(Test-Path $Python)) {
    Write-Host "Creating virtual environment..."
    & py -3.12-64 -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create virtual environment."
    }
}

# Install dependencies
Write-Host "Updating pip..."
& $Python -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "Failed to update pip."
}

Write-Host "Installing API dependencies..."
& $Python -m pip install -r (Join-Path $ProjectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install dependencies."
}

# Load environment variables
$EnvFile = Join-Path $ProjectRoot ".env"

if (!(Test-Path $EnvFile)) {
    throw ".env file not found. Create it from .env.example."
}

Get-Content -LiteralPath $EnvFile | ForEach-Object {
    $Line = $_.Trim()

    if (!$Line -or $Line.StartsWith("#")) {
        return
    }

    $Separator = $Line.IndexOf("=")
    if ($Separator -lt 1) {
        return
    }

    $Key = $Line.Substring(0, $Separator).Trim()
    $Value = $Line.Substring($Separator + 1).Trim()

    if (($Value.StartsWith('"') -and $Value.EndsWith('"')) -or
        ($Value.StartsWith("'") -and $Value.EndsWith("'"))) {
        $Value = $Value.Substring(1, $Value.Length - 2)
    }

    [Environment]::SetEnvironmentVariable($Key, $Value, "Process")
}

# Validate configuration
if ([string]::IsNullOrWhiteSpace($env:BOT_TOKEN)) {
    throw "BOT_TOKEN is empty in .env."
}

if ([string]::IsNullOrWhiteSpace($env:ADMIN_IDS)) {
    throw "ADMIN_IDS is empty in .env."
}

if ([string]::IsNullOrWhiteSpace($env:DB_PATH)) {
    throw "DB_PATH is empty in .env."
}

if (!(Test-Path -LiteralPath $env:DB_PATH)) {
    throw "Database file not found: $env:DB_PATH"
}

Write-Host "Checking existing SQLite schema (read-only)..."
& $Python (Join-Path $ProjectRoot "deploy\preflight.py") --db $env:DB_PATH
if ($LASTEXITCODE -ne 0) {
    throw "Database schema is incomplete. Run deploy\migrate_database.py --db <DB_PATH> and start again."
}

Write-Host "Database and schema are ready."
Write-Host "Starting API at http://localhost:8000"
Write-Host "Press Ctrl+C to stop."

& $Python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
