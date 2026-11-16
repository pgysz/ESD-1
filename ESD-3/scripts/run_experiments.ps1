<#
.SYNOPSIS
    Automates all Assignment 3 (Part B, Part C, and Part D.1-D.3) experiments across HTTP and gRPC.

.EXAMPLE
    .\scripts\run_experiments.ps1
    .\scripts\run_experiments.ps1 -Experiment part-d2-lr -Interface http
    .\scripts\run_experiments.ps1 -Experiment part-d3 -Rps 50 -Duration 60
#>
[CmdletBinding()]
param(
    [ValidateSet("all", "part-b", "part-c", "part-d1", "part-d2-rr", "part-d2-lr", "part-d3")]
    [string]$Experiment = "all",

    [ValidateSet("both", "http", "grpc")]
    [string]$Interface = "both",

    [int]$Rps = 50,
    [int]$Duration = 60,
    [int]$DelayMs = 200,
    [string]$PythonExe = "python",
    [switch]$SkipAnalyze
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

function Set-ReplicaBDelay {
    param([int]$Ms)
    $ControlDir = Join-Path $RepoRoot "data\control"
    if (-not (Test-Path $ControlDir)) {
        New-Item -ItemType Directory -Path $ControlDir -Force | Out-Null
    }
    $DelayFile = Join-Path $ControlDir "delay_B.ms"
    Set-Content -Path $DelayFile -Value "$Ms" -NoNewline -Encoding Ascii
    Write-Host "[control] replica-b delay_B.ms = ${Ms} ms" -ForegroundColor Cyan
    Start-Sleep -Seconds 1
}

function Set-EnvoyConfig {
    param([string]$ConfigFileName)
    $Src = Join-Path $RepoRoot "envoy\$ConfigFileName"
    $Dst = Join-Path $RepoRoot "envoy\active.yaml"
    if (-not (Test-Path $Src)) {
        throw "Envoy config not found: $Src"
    }
    Copy-Item -Path $Src -Destination $Dst -Force
    Write-Host "[envoy] activated $ConfigFileName -> envoy/active.yaml; restarting envoy..." -ForegroundColor Cyan
    docker compose restart envoy | Out-Host
    Wait-EnvoyReady
}

function Wait-EnvoyReady {
    $Deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $Deadline) {
        try {
            $Resp = Invoke-WebRequest -Uri "http://localhost:9901/ready" -UseBasicParsing -TimeoutSec 2
            if ($Resp.StatusCode -eq 200 -and $Resp.Content -match "LIVE") {
                Write-Host "[envoy] admin /ready = LIVE" -ForegroundColor Green
                return
            }
        } catch {
            # still starting
        }
        Start-Sleep -Milliseconds 500
    }
    throw "Timed out waiting for Envoy admin /ready at http://localhost:9901/ready"
}

function Ensure-ReplicaBHealthy {
    Write-Host "[docker] ensuring replica-b is running..." -ForegroundColor Cyan
    docker compose start replica-b | Out-Host
    $Deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $Deadline) {
        $Health = docker inspect --format "{{.State.Health.Status}}" (docker compose ps -q replica-b) 2>$null
        if ($Health -eq "healthy") {
            Write-Host "[docker] replica-b is healthy" -ForegroundColor Green
            return
        }
        Start-Sleep -Seconds 1
    }
    Write-Warning "replica-b health status did not report 'healthy' within 30s; waiting 5s fallback..."
    Start-Sleep -Seconds 5
}

function Invoke-LoadRun {
    param(
        [string]$RunName,
        [string]$Iface
    )
    $ResultsDir = Join-Path $RepoRoot "results"
    if (-not (Test-Path $ResultsDir)) {
        New-Item -ItemType Directory -Path $ResultsDir -Force | Out-Null
    }
    $OutJson = Join-Path $ResultsDir "${RunName}_${Iface}.json"
    Write-Host "`n=== Running $RunName ($Iface) at $Rps RPS for ${Duration}s ===" -ForegroundColor Yellow
    & $PythonExe "scripts/load_generator.py" `
        --interface $Iface `
        --rps $Rps `
        --duration $Duration `
        --output-json $OutJson
    if ($LASTEXITCODE -ne 0) {
        throw "load_generator.py failed for $RunName ($Iface) with exit code $LASTEXITCODE"
    }
}

function Invoke-FailureRecoveryRun {
    param([string]$Iface)
    $ResultsDir = Join-Path $RepoRoot "results"
    if (-not (Test-Path $ResultsDir)) {
        New-Item -ItemType Directory -Path $ResultsDir -Force | Out-Null
    }
    $OutJson = Join-Path $ResultsDir "part-d3_${Iface}.json"
    Ensure-ReplicaBHealthy
    Write-Host "[healthcheck] waiting 5s for Envoy active health checks (2 x 2s interval) to mark all 3 endpoints healthy..." -ForegroundColor Cyan
    Start-Sleep -Seconds 5

    $StopAt = if ($Duration -eq 60) { 15 } else { [math]::Max(2, [math]::Floor($Duration * 0.25)) }
    $StartAt = if ($Duration -eq 60) { 35 } else { [math]::Max($StopAt + 4, [math]::Floor($Duration * 0.58)) }

    Write-Host "`n=== Running part-d3 ($Iface) at $Rps RPS for ${Duration}s (stop replica-b @ ${StopAt}s, start @ ${StartAt}s) ===" -ForegroundColor Yellow
    $Job = Start-Job -ScriptBlock {
        param($Root, $Py, $Ifc, $TargetRps, $Dur, $JsonPath)
        Set-Location $Root
        & $Py "scripts/load_generator.py" `
            --interface $Ifc `
            --rps $TargetRps `
            --duration $Dur `
            --output-json $JsonPath 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "load_generator.py exited with code $LASTEXITCODE"
        }
    } -ArgumentList $RepoRoot, $PythonExe, $Iface, $Rps, $Duration, $OutJson

    try {
        Start-Sleep -Seconds $StopAt
        Write-Host "[fault @ ${StopAt}s] docker compose stop replica-b" -ForegroundColor Red
        docker compose stop replica-b | Out-Host

        $WaitBetween = [math]::Max(1, $StartAt - $StopAt)
        Start-Sleep -Seconds $WaitBetween
        Write-Host "[recovery @ ${StartAt}s] docker compose start replica-b" -ForegroundColor Green
        docker compose start replica-b | Out-Host

        Wait-Job -Job $Job | Out-Null
        Receive-Job -Job $Job | Out-Host
    } finally {
        Remove-Job -Job $Job -Force -ErrorAction SilentlyContinue
        Ensure-ReplicaBHealthy
    }
}

try {
    $Interfaces = if ($Interface -eq "both") { @("http", "grpc") } else { @($Interface) }
    $Experiments = if ($Experiment -eq "all") {
        @("part-b", "part-c", "part-d1", "part-d2-rr", "part-d2-lr", "part-d3")
    } else {
        @($Experiment)
    }

    Ensure-ReplicaBHealthy
    Set-ReplicaBDelay -Ms 0

    foreach ($Exp in $Experiments) {
        switch ($Exp) {
            "part-b" {
                Set-ReplicaBDelay -Ms 0
                Set-EnvoyConfig -ConfigFileName "envoy-part-a-single.yaml"
                foreach ($Iface in $Interfaces) {
                    Invoke-LoadRun -RunName "part-b" -Iface $Iface
                    Start-Sleep -Seconds 5
                }
            }
            "part-c" {
                Set-ReplicaBDelay -Ms 0
                Set-EnvoyConfig -ConfigFileName "envoy-part-c-rr.yaml"
                foreach ($Iface in $Interfaces) {
                    Invoke-LoadRun -RunName "part-c" -Iface $Iface
                    Start-Sleep -Seconds 5
                }
            }
            "part-d1" {
                Set-ReplicaBDelay -Ms 0
                Set-EnvoyConfig -ConfigFileName "envoy-part-d-weighted.yaml"
                foreach ($Iface in $Interfaces) {
                    Invoke-LoadRun -RunName "part-d1" -Iface $Iface
                    Start-Sleep -Seconds 5
                }
            }
            "part-d2-rr" {
                try {
                    Set-EnvoyConfig -ConfigFileName "envoy-part-c-rr.yaml"
                    Set-ReplicaBDelay -Ms $DelayMs
                    foreach ($Iface in $Interfaces) {
                        Invoke-LoadRun -RunName "part-d2-rr" -Iface $Iface
                        Start-Sleep -Seconds 5
                    }
                } finally {
                    Set-ReplicaBDelay -Ms 0
                }
            }
            "part-d2-lr" {
                try {
                    Set-EnvoyConfig -ConfigFileName "envoy-part-d-least-request.yaml"
                    Set-ReplicaBDelay -Ms $DelayMs
                    foreach ($Iface in $Interfaces) {
                        Invoke-LoadRun -RunName "part-d2-lr" -Iface $Iface
                        Start-Sleep -Seconds 5
                    }
                } finally {
                    Set-ReplicaBDelay -Ms 0
                }
            }
            "part-d3" {
                Set-ReplicaBDelay -Ms 0
                Set-EnvoyConfig -ConfigFileName "envoy-part-d-healthcheck.yaml"
                foreach ($Iface in $Interfaces) {
                    Invoke-FailureRecoveryRun -Iface $Iface
                    Start-Sleep -Seconds 5
                }
            }
        }
    }

    if ($Experiment -eq "all") {
        Write-Host "`n[restore] restoring healthy Part C round-robin setup with 0ms delay..." -ForegroundColor Cyan
        Set-ReplicaBDelay -Ms 0
        Ensure-ReplicaBHealthy
        Set-EnvoyConfig -ConfigFileName "envoy-part-c-rr.yaml"
    }

    if (-not $SkipAnalyze) {
        Write-Host "`n=== Running scripts/analyze_results.py ===" -ForegroundColor Cyan
        & $PythonExe "scripts/analyze_results.py"
    }
} finally {
    Pop-Location
}
