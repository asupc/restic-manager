#Requires -Version 5.1
<#
.SYNOPSIS
    Build locally and update the existing restic-manager container on FNOS.
.DESCRIPTION
    -Check only reads NAS state. -Load skips local build and deploys a trusted docker save archive.
    See README.md for prerequisites and SQLite rollback limitations.
.EXAMPLE
    .\scripts\deploy-nas.ps1 -Check
.EXAMPLE
    .\scripts\deploy-nas.ps1
.EXAMPLE
    .\scripts\deploy-nas.ps1 -Load .\.runtime-data\nas\restic-manager_20261219-123456-ab1234.tar
#>
[CmdletBinding(DefaultParameterSetName = 'Build')]
param(
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9_.@-]*$')]
    [string]$Nas = $(if ($env:FNOS_SSH) { $env:FNOS_SSH } else { 'fnos' }),
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')]
    [string]$Container = 'restic-manager',
    [ValidatePattern('^/[A-Za-z0-9_-][A-Za-z0-9_./-]*$')]
    [string]$RemoteReleaseDir = '/vol2/1000/docker/restic-manager-releases',
    [ValidateRange(1, 65535)] [int]$Port = 5051,
    [ValidateRange(10, 900)] [int]$HealthTimeout = 90,
    [Parameter(Mandatory, ParameterSetName = 'Load')] [string]$Load,
    [Parameter(Mandatory, ParameterSetName = 'Check')] [switch]$Check
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$helper = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'deploy-nas-remote.py') -Raw -Encoding UTF8
$sshOptions = @('-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=accept-new', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4')
$ssh = (Get-Command ssh.exe -CommandType Application).Source

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments, [string]$Action)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Action failed (exit $LASTEXITCODE)." }
}

function Invoke-Nas {
    param([string]$Action, [string]$Release = '-', [string]$Digest = '-', [string]$Image = '-')
    # OpenSSH joins its command arguments. All dynamic values here are validated or generated tokens.
    $command = "python3 -u - $Action $Container $Port $HealthTimeout $RemoteReleaseDir $Release $Digest $Image"
    $helper | & $ssh @sshOptions $Nas $command
    if ($LASTEXITCODE -ne 0) { throw "NAS $Action failed on $Nas (exit $LASTEXITCODE). See output above." }
}

function New-ImageArchive {
    param([string]$Docker, [string]$Image, [string]$Archive, [string]$Stage)
    $dotnet = (Get-Command dotnet.exe -CommandType Application).Source
    $npm = (Get-Command npm.cmd -CommandType Application).Source
    $publish = Join-Path $Stage 'restic-manager-release'
    $wwwroot = Join-Path $publish 'wwwroot'
    $project = Join-Path $repo 'ResticManager.Web\ResticManager.Web.csproj'
    $ui = Join-Path $repo 'ResticManager.Web\restic-manager-ui'
    Write-Host '==> Publish .NET and build Vue into an isolated staging directory'
    Invoke-Native $dotnet @('publish', $project, '-c', 'Release', '-o', $publish) '.NET publish'
    $oldOptions = $env:NODE_OPTIONS
    Push-Location -LiteralPath $ui
    try {
        # Vue CLI 4 uses webpack 4 (requires the legacy provider on modern Node versions).
        $env:NODE_OPTIONS = "$oldOptions --openssl-legacy-provider".Trim()
        Invoke-Native $npm @('ci', '--include=dev') 'npm ci'
        Invoke-Native $npm @('run', 'build', '--', '--dest', $wwwroot) 'Vue build'
    } finally {
        $env:NODE_OPTIONS = $oldOptions
        Pop-Location
    }
    foreach ($artifact in @('ResticManager.Web.dll', 'wwwroot\index.html', 'restic\0.18.1\restic')) {
        if (-not (Test-Path -LiteralPath (Join-Path $publish $artifact) -PathType Leaf)) {
            throw "Missing published artifact: $artifact"
        }
    }
    Write-Host "==> Build and save $Image"
    Invoke-Native $Docker @('build', '--load', '--platform', 'linux/amd64', '-t', $Image, '-f', (Join-Path $repo 'Dockerfile'), $Stage) 'Docker build'
    $partial = "$Archive.part"
    try {
        Invoke-Native $Docker @('save', '-o', $partial, $Image) 'Docker save'
        Move-Item -LiteralPath $partial -Destination $Archive
    } finally {
        if (Test-Path -LiteralPath $partial -PathType Leaf) { Remove-Item -LiteralPath $partial }
    }
}

Write-Host "==> Read-only preflight: $Nas / $Container"
Invoke-Nas 'check'
if ($Check) { return }

$scp = (Get-Command scp.exe -CommandType Application).Source
$release = (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
$expectedImage = '-'
if ($PSCmdlet.ParameterSetName -eq 'Load') {
    $item = Get-Item -LiteralPath $Load
    if ($item -isnot [IO.FileInfo]) { throw '-Load must point to a docker save file.' }
    $archive = $item.FullName
} else {
    $kiri = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Kiri\bin\docker.exe' }
    $docker = if ($kiri -and (Test-Path -LiteralPath $kiri -PathType Leaf)) { $kiri } else { (Get-Command docker.exe -CommandType Application).Source }
    Invoke-Native $docker @('version', '--format', '{{.Server.Os}}/{{.Server.Arch}}') 'Local Docker preflight'
    $archiveDir = Join-Path $repo '.runtime-data\nas'
    New-Item -ItemType Directory -Path $archiveDir -Force | Out-Null
    $archive = Join-Path $archiveDir "restic-manager_$release.tar"
    $expectedImage = "restic-manager:$release"
    $tempParent = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).ProviderPath
    $stage = (New-Item -ItemType Directory -Path (Join-Path $tempParent "restic-manager-$release")).FullName
    try {
        New-ImageArchive $docker $expectedImage $archive $stage
    } finally {
        $resolvedStage = (Resolve-Path -LiteralPath $stage).ProviderPath
        if ((Split-Path -Parent $resolvedStage) -ne $tempParent.TrimEnd('\')) {
            throw "Refusing to recursively delete staging outside the temporary directory: $resolvedStage"
        }
        Remove-Item -LiteralPath $resolvedStage -Recurse -Force
    }
}

Write-Host "==> Upload $archive"
$digest = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
Invoke-Nas 'prepare' $release
Invoke-Native $scp ($sshOptions + @($archive, "${Nas}:$RemoteReleaseDir/$release/image.tar.part")) 'SCP upload'
Write-Host '==> Verify archive, back up SQLite, replace container and check HTTP'
Invoke-Nas 'deploy' $release $digest $expectedImage
Write-Host "==> Done. Local archive: $archive"
