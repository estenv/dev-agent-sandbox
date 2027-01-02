# Run the Linux live suites (live.sh) inside the dedicated WSL distro, from Windows PowerShell:
#   .\tests\lifecycle\live-windows-full.ps1 [light|core|modules [MODULE...]|keyring|upgrade|full]
# Everything by default. It covers behavior inside the distro with the real image and tools;
# live-windows.ps1 covers sandbox.ps1 itself. The suites use their own state directory and
# remove only their own sandboxes.
$ErrorActionPreference = 'Stop'
$suites = @($args | ForEach-Object { $_ })
if (!$suites.Count) { $suites = @('full') }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$distribution = 'openshell-dev-sb'
$env:WSL_UTF8 = '1'

& (Join-Path $repo 'sandbox.ps1') setup
if ($LASTEXITCODE) { exit $LASTEXITCODE }

if (((& wsl.exe --list --verbose) -join "`n") -notmatch "(?m)$distribution\s+Running\s+2\s*$") {
    throw 'Expected a running WSL 2 distro.'
}
& wsl.exe --distribution $distribution --user sandbox --cd $repo --exec /bin/sandbox-host-run python3 -B tests/lifecycle/windows_suites.py @suites
exit $LASTEXITCODE
