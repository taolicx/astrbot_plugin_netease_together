# Windows PowerShell 5.1+ or PowerShell 7. No admin rights or global installs.
[CmdletBinding()]
param([string]$NodeArchive = "", [switch]$CheckOnly)
$ErrorActionPreference = "Stop"
$nodeVersion = "22.24.0"
$hash = "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366"
$base = $PSScriptRoot
$runtime = Join-Path $base "runtime"
$exe = Join-Path $runtime "node.exe"
$sidecar = Join-Path $base "sidecar.mjs"

function Test-ChatRuntime {
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Missing private Node runtime. Run install-windows.ps1 first." }
    $result = & $exe $sidecar --check
    if ($LASTEXITCODE -ne 0 -or ($result -join "") -notmatch '"sdk_ok"') {
        throw "Cloud IM SDK failed to initialize. Check Windows x64, Microsoft VC++ x64 runtime and the plugin path."
    }
    Write-Output "OK: Node.js 22 + node-nim 10.10.13 x64. SDK initialized offline. No account logged in."
}
if ($CheckOnly) {
    Test-ChatRuntime
    return
}
if (-not [Environment]::Is64BitOperatingSystem -or $env:OS -ne "Windows_NT") {
    throw "Requires Windows x64."
}

$oldPath = $env:Path
$oldPackage = $env:npm_package_version
$oldProgress = $ProgressPreference
try {
    if (-not (Test-Path -LiteralPath $runtime)) { New-Item -ItemType Directory -Path $runtime | Out-Null }
    if (-not $NodeArchive) {
        $NodeArchive = Join-Path $runtime "node-v$nodeVersion-win-x64.zip"
        if (-not (Test-Path -LiteralPath $NodeArchive) -or (Get-FileHash -LiteralPath $NodeArchive).Hash -ne $hash) {
            Write-Output "Downloading private Node.js $nodeVersion x64..."
            $ProgressPreference = "SilentlyContinue"
            Invoke-WebRequest -UseBasicParsing -Uri "https://nodejs.org/dist/v$nodeVersion/node-v$nodeVersion-win-x64.zip" -OutFile $NodeArchive -TimeoutSec 240
        }
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $NodeArchive).Hash -ne $hash) { throw "Unexpected Node archive checksum." }
    & tar.exe -xmf $NodeArchive -C $runtime --strip-components 1
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $exe)) { throw "Cannot unpack Node. Requires Windows Server 2019+ tar.exe." }
    $env:Path = "$runtime;$oldPath"
    Write-Output "Installing locked dependencies in the plugin directory..."
    & $exe (Join-Path $runtime "node_modules\npm\bin\npm-cli.js") ci --prefix $base --registry=https://registry.npmjs.org --no-audit --no-fund --ignore-scripts
    if ($LASTEXITCODE -ne 0) { throw "npm ci failed. Check access to registry.npmjs.org." }
    $env:npm_package_version = "10.10.13"
    & $exe (Join-Path $base "node_modules\node-nim\script\download-sdk.js")
    if ($LASTEXITCODE -ne 0) { throw "Cannot install SDK. Check access to NetEase IM." }
    Test-ChatRuntime
} finally {
    $env:Path = $oldPath
    $env:npm_package_version = $oldPackage
    $ProgressPreference = $oldProgress
}
