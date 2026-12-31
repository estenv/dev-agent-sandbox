# Run the Linux live suites (live.sh) inside the dedicated Podman machine, from Windows PowerShell:
#   .\tests\lifecycle\live-windows-full.ps1 [light|core|modules [MODULE...]|keyring|upgrade|full]
# Everything by default. It covers behavior inside the machine with the real image and tools;
# live-windows.ps1 covers sandbox.ps1 itself. The suites use their own state directory and
# remove only their own sandboxes.
$ErrorActionPreference = 'Stop'
$suites = @($args | ForEach-Object { $_ })
if (!$suites.Count) { $suites = @('full') }
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$machineName = 'openshell-dev-sb'
$distribution = "podman-$machineName"
$env:CONTAINERS_MACHINE_PROVIDER = 'wsl'
$env:WSL_UTF8 = '1'

& (Join-Path $repo 'sandbox.ps1') setup
if ($LASTEXITCODE) { exit $LASTEXITCODE }

$machine = ((& podman.exe machine inspect $machineName) -join "`n" | ConvertFrom-Json)[0]
$guestUser = $machine.SSHConfig.RemoteUsername
if ($machine.State -ne 'running' -or $machine.Rootful -or !$guestUser -or $guestUser -eq 'root') {
    throw 'Expected a running rootless machine.'
}
if (((& wsl.exe --list --verbose) -join "`n") -notmatch "(?m)$distribution\s+Running\s+2\s*$") {
    throw 'Expected a running WSL 2 distro.'
}
& wsl.exe --distribution $distribution --user $guestUser --cd $repo --exec python3 -B tests/lifecycle/windows_suites.py @suites
exit $LASTEXITCODE
