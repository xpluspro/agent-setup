$ErrorActionPreference = 'Stop'
$vault = $env:OMP_OP_VAULT
$itemName = $env:OMP_OP_ITEM
if (!$vault -or !$itemName) { throw 'Set OMP_OP_VAULT and OMP_OP_ITEM first.' }
$item = "op://$vault/$itemName"
$op = (Get-Command op -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source

if ($args.Count -eq 1 -and $args[0] -eq '-SaveConfig') {
    $yaml = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'models.yml'))
    & $op item edit $itemName --vault $vault "models_yaml[text]=$yaml" | Out-Null
    exit $LASTEXITCODE
}

if ($args.Count -eq 1 -and $args[0] -eq '-RestoreConfig') {
    $dir = if ($env:PI_CODING_AGENT_DIR) { $env:PI_CODING_AGENT_DIR } else { Join-Path $HOME '.omp/agent' }
    $dir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($dir)
    [void][IO.Directory]::CreateDirectory($dir)
    $dest = Join-Path $dir 'models.yml'
    $temp = Join-Path $dir ([IO.Path]::GetRandomFileName())
    try {
        & $op read "$item/models_yaml" --out-file $temp
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        if ([string]::IsNullOrWhiteSpace([IO.File]::ReadAllText($temp))) {
            throw 'The models_yaml field is empty.'
        }
        if ([IO.File]::Exists($dest)) {
            [IO.File]::Replace($temp, $dest, [System.Management.Automation.Language.NullString]::Value)
        } else {
            [IO.File]::Move($temp, $dest)
        }
        Write-Output "Restored $dest"
    } finally {
        [IO.File]::Delete($temp)
    }
    return
}

$agentDir = if ($env:PI_CODING_AGENT_DIR) { $env:PI_CODING_AGENT_DIR } else { Join-Path $HOME '.omp/agent' }
$agentDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($agentDir)
$extensionsDir = Join-Path $agentDir 'extensions'
$extensionDir = Join-Path $extensionsDir 'smart-provider'
$stageDir = Join-Path $extensionsDir ('.smart-provider-' + [guid]::NewGuid().ToString('N'))
$localExtension = Join-Path $PSScriptRoot 'llm-router/smart-provider'
[void][IO.Directory]::CreateDirectory($extensionsDir)
try {
    if ([IO.Directory]::Exists((Join-Path $localExtension 'src'))) {
        Copy-Item -LiteralPath $localExtension -Destination $stageDir -Recurse
    } else {
        $archive = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N') + '.zip')
        $extractDir = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
        try {
            Invoke-WebRequest -Uri 'https://github.com/xpluspro/llm-router/archive/56261bad81d312ea67a727c0f8edba8c3739f052.zip' -OutFile $archive
            Expand-Archive -LiteralPath $archive -DestinationPath $extractDir
            $source = Get-ChildItem -LiteralPath $extractDir -Directory | Select-Object -First 1
            Copy-Item -LiteralPath (Join-Path $source.FullName 'smart-provider') -Destination $stageDir -Recurse
        } finally {
            [IO.File]::Delete($archive)
            if ([IO.Directory]::Exists($extractDir)) { [IO.Directory]::Delete($extractDir, $true) }
        }
    }
    $channels = Join-Path $extensionDir 'channels.json'
    if ([IO.File]::Exists($channels)) { Copy-Item -LiteralPath $channels -Destination (Join-Path $stageDir 'channels.json') -Force }
    $cap = Join-Path $extensionDir '.context-cap'
    if ([IO.File]::Exists($cap)) { Copy-Item -LiteralPath $cap -Destination (Join-Path $stageDir '.context-cap') -Force }
    $prefs = Join-Path $extensionDir '.router-preferences.json'
    if ([IO.File]::Exists($prefs)) { Copy-Item -LiteralPath $prefs -Destination $stageDir -Force }
    if ([IO.Directory]::Exists($extensionDir)) { [IO.Directory]::Delete($extensionDir, $true) }
    [IO.Directory]::Move($stageDir, $extensionDir)
} finally {
    if ([IO.Directory]::Exists($stageDir)) { [IO.Directory]::Delete($stageDir, $true) }
}

$omp = (Get-Command omp -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$keys = & python (Join-Path $PSScriptRoot 'cap-context.py') --keys
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$schema = $keys | ConvertFrom-Json
$requiredKeys = @($schema.required)
$optionalKeys = @($schema.optional)
$previousKeys = @{}
foreach ($key in ($requiredKeys + $optionalKeys)) {
    $previousKeys[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
}
try {
    foreach ($key in $requiredKeys) {
        [Environment]::SetEnvironmentVariable($key, "$item/$key", 'Process')
    }
    # Only reference optional fields that exist, so older vault items still work.
    $providerJson = & $op item get $itemName --vault $vault --format json
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $providerFields = ($providerJson | ConvertFrom-Json).fields
    foreach ($key in $optionalKeys) {
        if ($providerFields | Where-Object { ($_.label -eq $key -or $_.id -eq $key) -and -not [string]::IsNullOrEmpty($_.value) }) {
            [Environment]::SetEnvironmentVariable($key, "$item/$key", 'Process')
        }
    }
    & $op run -- python (Join-Path $PSScriptRoot 'cap-context.py')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $op run -- $omp @args
    exit $LASTEXITCODE
} finally {
    foreach ($key in ($requiredKeys + $optionalKeys)) {
        Set-Item -LiteralPath "Env:$key" -Value $previousKeys[$key]
    }
}
