param(
    [Parameter(Mandatory, Position=0)]
    [ValidatePattern('^[a-zA-Z0-9_][a-zA-Z0-9_.@:\[\]-]*$')]
    [string]$Server,

    [Parameter(Mandatory, Position=1)]
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
    [string]$Container
)
$ErrorActionPreference = 'Stop'
# The script is ASCII. Strip CR introduced by the Windows text pipeline.
foreach ($entry in @('cap-context.py', 'setup')) {
    $source = Join-Path $PSScriptRoot $entry
    $install = 'set -eu; umask 077; mkdir -p ~/.local/bin; cd ~/.local/bin; f=$(mktemp .omp-install.XXXXXX); tr -d \\015 > $f; chmod 700 $f; mv -f $f ' + $entry
    Get-Content -LiteralPath $source | ssh -T $Server "docker exec -i $Container sh -c '$install'"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

ssh -tt $Server "docker exec -it $Container sh -c '~/.local/bin/setup && ~/.omp/auth && . ~/.config/omp/shell.sh && omp'"
exit $LASTEXITCODE
