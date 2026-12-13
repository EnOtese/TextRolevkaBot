<#
.SYNOPSIS
    Automated test, mobile bundle build, commit, and push script for TextRolevkaBot.
.EXAMPLE
    .\sync.ps1 -Message "feat: update encounters"
    .\sync.ps1 -Message "release: v1.0.0" -Tag "v1.0.0"
    .\sync.ps1 -SkipTests -Message "docs: update README"
#>
param(
    [string]$Message = "chore: sync project ($(Get-Date -Format 'yyyy-MM-dd HH:mm'))",
    [string]$Tag = "",
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$Python = if (Test-Path ".venv\Scripts\python.exe") { ".venv\Scripts\python.exe" } else { "python" }

if (-not $SkipTests) {
    Write-Host "[1/4] Running pytest..." -ForegroundColor Cyan
    & $Python -m pytest
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Tests failed. Aborting sync."
        exit $LASTEXITCODE
    }
} else {
    Write-Host "[1/4] Skipping tests (-SkipTests)." -ForegroundColor Yellow
}

Write-Host "[2/4] Building TextRolevkaBot_mobile.py..." -ForegroundColor Cyan
& $Python build_single_file.py
if ($LASTEXITCODE -ne 0) {
    Write-Error "Build failed. Aborting sync."
    exit $LASTEXITCODE
}

if (Test-Path "android_termux") {
    Copy-Item "TextRolevkaBot_mobile.py" "android_termux\TextRolevkaBot_mobile.py" -Force
}

Write-Host "[3/4] Committing changes..." -ForegroundColor Cyan
git add -A
$changes = git status --porcelain
if ($changes) {
    git commit -m $Message
    if ($LASTEXITCODE -ne 0) {
        Write-Error "git commit failed."
        exit $LASTEXITCODE
    }
} else {
    Write-Host "No changes to commit." -ForegroundColor Gray
}

if ($Tag -ne "") {
    Write-Host "Creating tag $Tag..." -ForegroundColor Cyan
    git tag $Tag
    if ($LASTEXITCODE -ne 0) {
        Write-Error "git tag failed."
        exit $LASTEXITCODE
    }
}

Write-Host "[4/4] Pushing to origin/main..." -ForegroundColor Cyan
git push -u origin main
if ($LASTEXITCODE -ne 0) {
    Write-Error "git push failed."
    exit $LASTEXITCODE
}

if ($Tag -ne "") {
    git push origin $Tag
    if ($LASTEXITCODE -ne 0) {
        Write-Error "git push tag failed."
        exit $LASTEXITCODE
    }
}

Write-Host "Sync complete!" -ForegroundColor Green
