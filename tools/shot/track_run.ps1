#Requires -Version 7.5
# Track a shot, ask for its approval with the playblast, and bring it into the layout once it is
# approved (demo piece 3, ADR-046).
#
#   pwsh -File tools/shot/track_run.ps1 -Shot <shot folder>              track it, ask, wait, import
#   pwsh -File tools/shot/track_run.ps1 -Shot <shot folder> -Track v003  ask about a version already made;
#                                                                        run again later it is the same
#                                                                        request (same id), so it only waits
#   ... -NoWait                                                          ask, and leave the wait for later
#
# -Plate names the plate's first frame, for a shot with more than one plate.
# -Matte names the roto's first frame, or none: without it the newest element 01 is taken for it.
# -Blender is the Blender the scripts run in (5.2; else the PATH's). -PathMap and -Logs go to the
# bjorn command, which has its own defaults (BJORN_PATH_MAP, BJORN_LOGS): give the ones the
# cockpit reads, or the request does not show there.
#
# The decision is a person's: in the cockpit (the request shows with the playblast as its
# preview) or `pnpm bjorn approve <trace>`. A track that fails track_shot.py's own checks is
# never asked about: it is for a person to track. Nothing is imported without an approval, and the
# camera records who gave it (import_track.py).
param(
    [Parameter(Mandatory)][string]$Shot,
    [string]$Track,
    [string]$Plate,
    [string]$Matte,
    [string]$Truth,
    [string]$Blender = 'blender',
    [string]$PathMap,
    [string]$Logs,
    [int]$TtlSec = 86400,
    [switch]$NoWait
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new()  # what bjorn and Blender print: a name in it may have any letter
$Repo = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Shot = (Resolve-Path -LiteralPath $Shot).ProviderPath
# pnpm runs in the repo, so a path that is relative here is made whole first
function Get-Whole([string]$Path) { $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path) }
$mapArgs = @(); if ($PathMap) { $mapArgs = @('--path-map', (Get-Whole $PathMap)) }
$plateArgs = @(); if ($Plate) { $plateArgs = @('--plate', (Get-Whole $Plate)) }
$logArgs = @(); if ($Logs) { $logArgs = @('--logs', (Get-Whole $Logs)) }
$name = Split-Path -Leaf $Shot
$record = Get-Content -Raw -LiteralPath (Join-Path $Shot 'shot.json') | ConvertFrom-Json
if ($record.PSObject.Properties.Name -notcontains 'content_flags') {
    # the bjorn command refuses it too, but only once the track is made
    Write-Host "NOT TRACKED: nobody has said which content flags apply to $name, so nobody can be asked about its track. Put content_flags in its shot.json ([] when none does)" -ForegroundColor Red
    exit 1
}
$target = "$($record.show)/$($record.sequence)/$($record.shot)"

function Invoke-Harness([string[]]$HarnessArgs) {
    $out = & pnpm --silent --dir $Repo bjorn @HarnessArgs 2>&1 | ForEach-Object { "$_" }
    return @{ Code = $LASTEXITCODE; Lines = $out }
}

if (-not $Track) {
    $extra = @(); if ($Truth) { $extra += @('--truth', $Truth) }; if ($Matte) { $extra += @('--matte', $Matte) }
    & $Blender --background --factory-startup --python (Join-Path $PSScriptRoot 'track_shot.py') -- $Shot @plateArgs @extra 2>&1 |
        ForEach-Object { "$_" } | Where-Object { $_ -match '^(TRACKED|NOT PUBLISHED|STOPPED|plate )' -or $_ -match 'Error' } | Tee-Object -Variable lines
    $done = $lines | Where-Object { $_ -match '^TRACKED (v[0-9]{3}) ' } | Select-Object -Last 1
    if (-not $done) {
        $why = if ($lines -match '^NOT PUBLISHED') { 'the track failed its own checks, so it is for a person to track' } else { 'track_shot.py stopped' }
        Write-Host "NOT TRACKED: $why (see above)" -ForegroundColor Red
        exit 1
    }
    $Track = ([regex]::Match($done, '^TRACKED (v[0-9]{3})')).Groups[1].Value
}
$folder = Join-Path $Shot "track\$Track"
$report = Get-Content -Raw -LiteralPath (Join-Path $folder 'report.json') | ConvertFrom-Json
$movie = Join-Path $folder "${name}_track_${Track}_playblast.mov"
if (-not (Test-Path -LiteralPath $movie)) { throw "No playblast at ${movie}: a version made before the playblast cannot be asked about" }
$blast = $report.playblast
$summary = "bring $name's track $Track into its layout: solve $($report.error_px) px, $($report.frames_solved) of $($report.frames) frames, reprojection $($blast.reprojection_px.mean) px (worst $($blast.reprojection_px.worst)), jitter $($blast.jitter_cm.median) cm"

# The camera's own hash is in what is asked: a version made again under a number is another question
function Get-CameraHash { (Get-FileHash -LiteralPath (Join-Path $folder "${name}_track_${Track}.abc")).Hash.Substring(0, 12).ToLowerInvariant() }
$hash = Get-CameraHash
$asked = Invoke-Harness (@('approval', 'request', '--target', $target, '--tool', 'track_shot', '--subject', "track_${Track}_$hash",
    '--summary', $summary, '--preview', $movie, '--ttl', "$TtlSec", '--shot-record', (Join-Path $Shot 'shot.json'), '--json') + $mapArgs + $logArgs)
if ($asked.Code -ne 0) { $asked.Lines | Write-Host; throw 'The approval request failed' }
$request = ($asked.Lines | Where-Object { $_ -match '^\{' } | Select-Object -Last 1) | ConvertFrom-Json -DateKind String
$verb = if ($request.published) { 'Asked' } else { 'Already asked' }
Write-Host "$verb for approval of $Track ($($request.approval_id), open until $($request.expires_at), now $($request.state))" -ForegroundColor Cyan
Write-Host "  decide in the cockpit, or: pnpm bjorn approve $($request.trace_id) --approval $($request.approval_id)"
if ($NoWait) {
    $given = foreach ($key in 'Plate', 'Blender', 'PathMap', 'Logs') { if ($PSBoundParameters[$key]) { " -$key `"$($PSBoundParameters[$key])`"" } }
    Write-Host "  then: pwsh -File `"$PSCommandPath`" -Shot `"$Shot`" -Track $Track$(-join $given)"
    exit 0
}

$waited = Invoke-Harness (@('approval', 'wait', $request.approval_id, '--json') + $logArgs)
$outcome = ($waited.Lines | Where-Object { $_ -match '^\{' } | Select-Object -Last 1) | ConvertFrom-Json -DateKind String
if ($waited.Code -ne 0) {
    $why = if ($outcome) { "$($outcome.state)$(if ($outcome.reason) { ": $($outcome.reason)" })" } else { ($waited.Lines -join ' ') }
    Write-Host "NOT IMPORTED: the track was not approved ($why)" -ForegroundColor Red
    exit $waited.Code
}
Write-Host "Approved by $($outcome.decision_by)" -ForegroundColor Green
if ((Get-CameraHash) -ne $hash) {
    Write-Host "NOT IMPORTED: $Track was made again while its approval was open, so what was approved is not what is there. Run this again to ask about it" -ForegroundColor Red
    exit 1
}
$layout = Join-Path $Shot "layout\${name}_layout.blend"
& $Blender --background --factory-startup $layout --python (Join-Path $PSScriptRoot 'import_track.py') -- $Shot --track $Track `
    --approval $request.approval_id --approved-by $outcome.decision_by @plateArgs 2>&1 |
    ForEach-Object { "$_" } | Where-Object { $_ -match '^(TRACK_IMPORTED|STOPPED)|Error' }
exit $LASTEXITCODE
