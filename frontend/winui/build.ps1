<#
.SYNOPSIS
  Build / test entry for the WinUI P1 prototype (frontend/winui).

.DESCRIPTION
  * Check (default): read-only. Reports the .NET SDK found and anything missing. Writes nothing.
  * Test:  builds VideoRepublishForge.Tests (+ Contracts) and runs the unit tests.
  * Build: Test + builds VideoRepublishForge.Frontend (WinUI 3, unpackaged, x64).

  Rules (plan sections 3.3 / 8.1, AGENTS.md):
  * Never installs anything and never changes global settings. A missing SDK is only REPORTED.
  * All output goes under local_data\build\winui (obj/bin) - nothing is generated inside the source tree.
  * NuGet and dotnet state is redirected to local_data\cache\nuget and local_data\cache\dotnet, via
    environment variables of THIS process only (not persisted).
  * A project-local SDK (local_data\cache\dotnet) is preferred over the global dotnet when present.
  * Do not run Test/Build while the Python serial test lane or other heavy tasks are running.

  Script text is ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less files as ANSI.

.PARAMETER Task
  Check | Test | Build

.PARAMETER Configuration
  Debug | Release

.PARAMETER SelfContained
  Try the self-contained deployment variant of the front end (-p:VrfSelfContained=true -r win-x64).

.PARAMETER Platform
  Only x64 is declared by the prototype. x86 / ARM64 are not claimed until built and run.

.PARAMETER PythonExecutable
  Optional project venv Python path, for an isolated checkout without its own venv.

.PARAMETER DotnetExecutable
  Optional dotnet path, for an isolated checkout without its own SDK.

.PARAMETER BuildRootOverride
  Optional alternative build root, for building next to a running instance whose files lock the default output. It must stay below
  local_data/build/winui (the MSBuild guard in Directory.Build.targets refuses anything else).
#>
[CmdletBinding()]
param(
    [ValidateSet('Check', 'Test', 'Build')]
    [string]$Task = 'Check',

    [ValidateSet('Debug', 'Release')]
    [string]$Configuration = 'Debug',

    [ValidateSet('x64')]
    [string]$Platform = 'x64',

    [switch]$SelfContained,

    [string]$PythonExecutable,

    [string]$DotnetExecutable,

    [string]$BuildRootOverride
)

$ErrorActionPreference = 'Stop'

$WinUiRoot = $PSScriptRoot
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$ProjectPython = if ($PythonExecutable) { $PythonExecutable } else { Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $ProjectPython -PathType Leaf)) {
    Write-Host 'ERROR: the project venv Python path is required to resolve managed build paths.'
    exit 2
}
$ProjectPython = (Resolve-Path -LiteralPath $ProjectPython).Path
Push-Location -LiteralPath $RepoRoot
try {
    $PathJson = & $ProjectPython -B -c 'import json; from subforge_app.local_data_paths import frontend_winui_build_paths; print(json.dumps(frontend_winui_build_paths()))'
    if ($LASTEXITCODE -ne 0) { throw 'Unable to resolve centralized paths.' }
    $ManagedPaths = $PathJson | ConvertFrom-Json
}
finally { Pop-Location }
$BuildRoot = if ($BuildRootOverride) { $BuildRootOverride } else { $ManagedPaths.build }
$NuGetRoot = $ManagedPaths.nuget
$DotnetHome = $ManagedPaths.dotnet
$BuildTemp = $ManagedPaths.temp
$SdkPin = Get-Content -LiteralPath (Join-Path $WinUiRoot 'global.json') -Raw | ConvertFrom-Json
$MinSdk = [version]$SdkPin.sdk.version

# Exit codes: 0 ok, 2 missing prerequisites, 3 build output found in the source tree, 4 build/test failure.

function Write-Section([string]$Text) { Write-Host ''; Write-Host "== $Text" }

# --- 1. Locate dotnet (project-local SDK first, then PATH). Read-only. -----------------------------------
function Find-Dotnet {
    if ($DotnetExecutable) {
        if (Test-Path -LiteralPath $DotnetExecutable -PathType Leaf) {
            return (Resolve-Path -LiteralPath $DotnetExecutable).Path
        }
        return $null
    }
    $candidates = @(
        (Join-Path $DotnetHome 'sdk\dotnet.exe'),
        (Join-Path $DotnetHome 'dotnet.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    $cmd = Get-Command dotnet -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$Dotnet = Find-Dotnet
$Missing = New-Object System.Collections.Generic.List[string]
$BestSdk = $null
$SdkList = @()

if (-not $Dotnet) {
    if ($DotnetExecutable) { $Missing.Add('explicit dotnet CLI path does not exist') }
    else { $Missing.Add('dotnet CLI (not found in local_data\cache\dotnet and not on PATH)') }
}
else {
    # A project-local dotnet must resolve its own SDKs, not the global ones.
    $env:DOTNET_ROOT = Split-Path -Parent $Dotnet
    $env:DOTNET_MULTILEVEL_LOOKUP = '0'
    $env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    $env:DOTNET_NOLOGO = '1'
    $SdkList = @(& $Dotnet --list-sdks 2>$null)
    foreach ($line in $SdkList) {
        if ($line -match '^(\d+\.\d+\.\d+)') {
            $v = [version]$Matches[1]
            if ($v -ge $MinSdk -and $v.Major -eq 8) {
                if (-not $BestSdk -or $v -gt $BestSdk) { $BestSdk = $v }
            }
        }
    }
    if (-not $BestSdk) { $Missing.Add(".NET SDK >= $MinSdk in the pinned 8.x family") }
    Push-Location -LiteralPath $WinUiRoot
    try {
        $SelectedSdk = @(& $Dotnet --version 2>$null) -join ''
        if ($LASTEXITCODE -ne 0) { $Missing.Add('global.json SDK selection failed') }
    }
    finally { Pop-Location }
}

Write-Section 'Environment (read-only)'
Write-Host "Repo root       : $RepoRoot"
Write-Host "dotnet          : $(if ($Dotnet) { $Dotnet } else { '<not found>' })"
if ($SdkList.Count -gt 0) { $SdkList | ForEach-Object { Write-Host "  SDK           : $_" } } else { Write-Host '  SDK           : <none>' }
Write-Host "OS architecture : $env:PROCESSOR_ARCHITECTURE"
Write-Host "Build root      : $BuildRoot"
Write-Host "NuGet cache     : $NuGetRoot"
Write-Host "dotnet home     : $DotnetHome"

if ($Missing.Count -gt 0) {
    Write-Section 'Missing prerequisites (nothing was installed)'
    $Missing | ForEach-Object { Write-Host "  - $_" }
    Write-Host ''
    Write-Host 'Install the .NET 8 SDK yourself (project-local placement under local_data\cache\dotnet is preferred),'
    Write-Host 'then re-run this script. This script never installs software.'
    exit 2
}

if ($Task -eq 'Check') {
    Write-Host ''
    Write-Host "Check passed: SDK $BestSdk is available. Use -Task Test or -Task Build."
    exit 0
}

# --- 2. Redirect caches (this process only) ----------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $BuildRoot, $NuGetRoot, $DotnetHome, $BuildTemp | Out-Null
$NuGetPackages = Join-Path $NuGetRoot 'packages'
$NuGetHttp = Join-Path $NuGetRoot 'http-cache'
$NuGetPlugins = Join-Path $NuGetRoot 'plugins-cache'
$NuGetScratch = Join-Path $NuGetRoot 'scratch'
New-Item -ItemType Directory -Force -Path $NuGetPackages, $NuGetHttp, $NuGetPlugins, $NuGetScratch | Out-Null

$env:NUGET_PACKAGES = $NuGetPackages
$env:NUGET_HTTP_CACHE_PATH = $NuGetHttp
$env:NUGET_PLUGINS_CACHE_PATH = $NuGetPlugins
$env:NUGET_SCRATCH = $NuGetScratch
$env:TEMP = $BuildTemp
$env:TMP = $BuildTemp
$env:DOTNET_CLI_HOME = $DotnetHome
$env:DOTNET_SKIP_FIRST_TIME_EXPERIENCE = '1'
$env:DOTNET_GENERATE_ASPNET_CERTIFICATE = 'false'
$env:MSBUILDDISABLENODEREUSE = '1'

# Verify the redirect really took effect (do not assume).
$effective = @(& $Dotnet nuget locals global-packages --list 2>$null) -join ' '
if ($effective -notmatch [regex]::Escape($NuGetPackages)) {
    Write-Host "ERROR: NuGet global-packages is not redirected. Reported: $effective"
    exit 4
}
Write-Host "NuGet global-packages -> $NuGetPackages (verified)"

# --- 3. Build / test ---------------------------------------------------------------------------------------------
$common = @('-c', $Configuration, '-nodeReuse:false', '-p:UseSharedCompilation=false', '-nologo', "-p:VrfBuildRoot=$BuildRoot\")

function Invoke-Dotnet([string[]]$DotnetArgs, [string]$What) {
    Write-Section $What
    Push-Location -LiteralPath $WinUiRoot
    try { & $Dotnet @DotnetArgs; $ToolExitCode = $LASTEXITCODE }
    finally { Pop-Location }
    if ($ToolExitCode -ne 0) {
        Write-Host "FAILED ($What), exit code $ToolExitCode"
        exit 4
    }
}

$contracts = Join-Path $WinUiRoot 'VideoRepublishForge.Contracts\VideoRepublishForge.Contracts.csproj'
$tests = Join-Path $WinUiRoot 'VideoRepublishForge.Tests\VideoRepublishForge.Tests.csproj'
$frontend = Join-Path $WinUiRoot 'VideoRepublishForge.Frontend\VideoRepublishForge.Frontend.csproj'

Invoke-Dotnet (@('test', $tests) + $common) 'Unit tests (Contracts + Tests)'

if ($Task -eq 'Build') {
    # The application icon is a build product (never committed): render it from the product SVG with the project venv, then hand
    # the path to MSBuild. A failure only warns - the app still builds, with the default icon (MainWindow skips SetIcon).
    Write-Section 'Application icon (from resources/branding/videorepublishforge.svg)'
    $IconPath = $ManagedPaths.app_icon
    $IconScript = Join-Path $WinUiRoot 'branding\make_icon.py'
    Push-Location -LiteralPath $RepoRoot
    try { & $ProjectPython -B $IconScript --output $IconPath; $IconExitCode = $LASTEXITCODE }
    finally { Pop-Location }
    $IconArgs = @()
    if ($IconExitCode -eq 0 -and (Test-Path -LiteralPath $IconPath -PathType Leaf)) { $IconArgs = @("-p:VrfAppIcon=$IconPath") }
    else { Write-Host "WARNING: the application icon could not be generated (exit code $IconExitCode); building without it." }
    $args2 = @('build', $frontend) + $common + $IconArgs + @("-p:Platform=$Platform")
    if ($SelfContained) { $args2 += @('-p:VrfSelfContained=true', '-r', 'win-x64') }
    Invoke-Dotnet $args2 'WinUI front end (unpackaged, x64)'
}

# --- 4. Source tree must stay clean ---------------------------------------------------------------------------
Write-Section 'Source tree check'
$offenders = @(Get-ChildItem -LiteralPath $WinUiRoot -Recurse -Force -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -in @('bin', 'obj', '.vs') })
if ($offenders.Count -gt 0) {
    Write-Host 'ERROR: build artefact directories found inside the source tree:'
    $offenders | ForEach-Object { Write-Host "  $($_.FullName)" }
    exit 3
}
Write-Host "OK: no bin/obj/.vs directories under $WinUiRoot"
Write-Host "Outputs are under $BuildRoot"
exit 0
