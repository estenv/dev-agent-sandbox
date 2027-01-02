# Test the NixOS WSL host on Windows: test.ps1 run | test.ps1 recovery | test.ps1 suites SUITE...
# Expects the build job's files in .\artifacts. Uses only the distros it creates; run it on a disposable machine.
$ErrorActionPreference = 'Stop'
$mode = $args[0]
$suites = @($args | Select-Object -Skip 1)
$distro = 'sandbox-host'
$peer = 'Ubuntu-24.04'
$env:WSL_UTF8 = '1'
$artifacts = (Resolve-Path 'artifacts').ProviderPath
$root = Join-Path $env:RUNNER_TEMP 'wsl'
$lap = [Diagnostics.Stopwatch]::StartNew()
$failures = [Collections.Generic.List[string]]::new()

function Assert([bool]$condition, [string]$message) { if (!$condition) { throw $message } }
# Run a named check. Later checks still run, so that one push answers as many questions as possible.
function Step([string]$title, [scriptblock]$body) {
    Write-Host "::group::$title"
    $lap.Restart()
    $problem = $null
    try { & $body } catch { $problem = $_.Exception.Message }
    Write-Host '::endgroup::'
    $result = if ($problem) { $failures.Add($title); "FAILED: $problem" } else { 'ok' }
    $line = '{0} - {1} ({2:F0}s)' -f $result, $title, $lap.Elapsed.TotalSeconds
    Write-Host $line
    Add-Content $env:GITHUB_STEP_SUMMARY "- $line"
}
function Import-Image([string]$image) {
    $null = New-Item -ItemType Directory -Force "$root\$distro"
    & wsl.exe --import $distro "$root\$distro" "$artifacts\$image" --version 2
    Assert ($LASTEXITCODE -eq 0) 'import failed'
}
# WSL stops an idle distro, so hold a session open, as the launcher would.
function Start-Distro([string]$name, [string]$user) {
    Start-Process wsl.exe "-d $name -u $user --cd / --exec /bin/sh -c `"exec sleep 86400`"" -WindowStyle Hidden
    Start-Sleep 3
}
function Guest {
    $folder = (& wsl.exe -d $distro -u root --cd "$PSScriptRoot" --exec /bin/bash -lc pwd) | Select-Object -Last 1
    & wsl.exe -d $distro -u sandbox --cd / --exec /bin/bash -l "$folder/guest.sh" @args | Out-Host
    Assert ($LASTEXITCODE -eq 0) "guest step '$args' exited with $LASTEXITCODE"
}
function Invoke-Root([string]$command) {
    & wsl.exe -d $distro -u root --cd $artifacts --exec /bin/bash -lc $command | Out-Host
}
function Assert-Version([string]$version) {
    Invoke-Root "grep -qx $version /etc/sandbox-host-version"
    Assert ($LASTEXITCODE -eq 0) "expected host version $version"
}
# Run a command the way sandbox.ps1 does and return its output.
function Invoke-Run {
    $output = (& wsl.exe -d $distro -u sandbox --cd / --exec /bin/sandbox-host-run @args) -join "`n"
    Write-Host $output
    Assert ($LASTEXITCODE -eq 0) "'$args' exited with $LASTEXITCODE"
    $output.Trim()
}
# What the launcher would do: install and restart. The host confirms a healthy update; another restart rolls back.
function Update-Host([string]$closure, [string]$system) {
    Invoke-Root "sandbox-host-update install $closure $system"
    Assert ($LASTEXITCODE -eq 0) 'the update did not install'
    foreach ($boot in 1..3) {
        & wsl.exe --terminate $distro | Out-Host
        Start-Distro $distro sandbox
        & wsl.exe -d $distro -u sandbox --cd / --exec /bin/bash -lc sandbox-host-health | Out-Host
        if ($LASTEXITCODE -eq 0) {
            Write-Host "healthy on boot $boot"
            Invoke-Root 'for _ in {1..30}; do [[ ! -e /var/lib/sandbox-host/previous ]] && exit; sleep 1; done; exit 1'
            Assert ($LASTEXITCODE -eq 0) 'the host did not confirm a healthy update'
            return
        }
        Write-Host "boot $boot is not healthy"
    }
    throw 'the host did not recover'
}
function Restart-Wsl { & wsl.exe --shutdown; Start-Sleep 5 }

& wsl.exe --version
if ($mode -eq 'suites') {
    Step 'import' { Import-Image 'new.wsl'; Start-Distro $distro sandbox; Guest prepare }
    if ($failures.Count) { exit 1 }
    foreach ($suite in $suites) { Step "live suite: $suite" { Guest live $suite } }
} elseif ($mode -eq 'run') {
    Step 'import' { Import-Image 'new.wsl' }
    if ($failures.Count) { exit 1 }
    Step 'a first command reaches a stable Python path' {
        $python = Invoke-Run python3 -c 'import sys; print(sys.executable)'
        Assert ($python -ceq '/run/current-system/sw/bin/python3') "unexpected interpreter: $python"
    }
    Step 'rootless Podman works' { Assert ((Invoke-Run podman info --format '{{.Host.Security.Rootless}} {{.Host.CgroupManager}}') -ceq 'true systemd') 'unexpected Podman' }
    Step 'Windows programs start' {
        Assert ((Invoke-Run powershell.exe -NoProfile -Command 'Write-Output interop-ok') -ceq 'interop-ok') 'no interop'
        Assert ((Invoke-Run wslpath -u 'C:\Windows') -ceq '/mnt/c/Windows') 'no path translation'
    }
    Step 'the host keeps running without a session' {
        $boot = Invoke-Run cat /proc/sys/kernel/random/boot_id
        $since = Invoke-Run systemctl show --property UserspaceTimestampMonotonic
        Start-Sleep 150
        Assert ((& wsl.exe --list --running --quiet) -ccontains $distro) 'WSL stopped the idle host'
        Assert ((Invoke-Run cat /proc/sys/kernel/random/boot_id) -ceq $boot) 'WSL restarted'
        Assert ((Invoke-Run systemctl show --property UserspaceTimestampMonotonic) -ceq $since) 'the host restarted'
        Assert ((Invoke-Run pgrep -cx sleep) -ceq '1') 'expected one keep-alive process'
    }
    foreach ($try in 1..3) {
        Step "a command starts a stopped host $try" {
            & wsl.exe --terminate $distro
            Assert ((Invoke-Run podman info --format '{{.Host.Security.Rootless}}') -ceq 'true') 'no rootless Podman'
        }
    }
} else {
    $paths = Get-Content -Raw "$artifacts\paths.json" | ConvertFrom-Json
    Step 'import the previous release' { Import-Image 'old.wsl'; Start-Distro $distro sandbox; Guest prepare }
    if ($failures.Count) { exit 1 }
    Step 'create a sandbox' { Guest create; Guest verify }
    foreach ($try in 1..3) {
        Step "distro restart $try" { & wsl.exe --terminate $distro; Start-Distro $distro sandbox; Guest verify }
        Step "WSL shutdown $try" { Restart-Wsl; Start-Distro $distro sandbox; Guest verify }
    }
    Step 'install a second distro with user ID 1000' {
        & wsl.exe --install $peer --no-launch | Out-Host
        & wsl.exe -d $peer -u root --cd / --exec sh -c 'useradd -m -u 1000 peer && printf ''[boot]\nsystemd=true\n[user]\ndefault=peer\n'' > /etc/wsl.conf' | Out-Host
        Assert ($LASTEXITCODE -eq 0) 'could not prepare the second distro'
    }
    foreach ($try in 1..3) {
        Step "second distro starts first $try" { Restart-Wsl; Start-Distro $peer peer; Start-Distro $distro sandbox; Guest verify }
        Step "second distro starts last $try" { Restart-Wsl; Start-Distro $distro sandbox; Start-Distro $peer peer; Guest verify }
    }
    # Control, reported only: two distros that share user ID 1000, as a Podman machine and Ubuntu do.
    Write-Host '::group::control: two distros with user ID 1000'
    & wsl.exe --terminate $peer
    & wsl.exe --export $peer "$root\peer.tar"
    $null = New-Item -ItemType Directory -Force "$root\peer-copy"
    & wsl.exe --import peer-copy "$root\peer-copy" "$root\peer.tar" --version 2
    Restart-Wsl
    Start-Distro $peer peer; Start-Distro peer-copy peer; Start-Sleep 20
    foreach ($name in $peer, 'peer-copy') {
        $state = & wsl.exe -d $name -u root --cd / --exec systemctl is-active user@1000.service
        Write-Host "control $name user session: $state"
        Add-Content $env:GITHUB_STEP_SUMMARY "- control (not a check): $name user session with a shared user ID: $state"
    }
    & wsl.exe --unregister peer-copy
    & wsl.exe --unregister $peer
    Write-Host '::endgroup::'
    Step 'update to the next release' { Guest stop; Update-Host update.closure $paths.new; Assert-Version 2; Guest verify }
    Step 'the update persists' { Restart-Wsl; Start-Distro $distro sandbox; Assert-Version 2; Guest verify }
    Step 'an unhealthy update rolls back' { Guest stop; Update-Host broken.closure $paths.broken; Assert-Version 2; Guest verify }
    Step 'an unbootable update rolls back' { Guest stop; Update-Host broken.closure $paths.unbootable; Assert-Version 2; Guest verify }
    Step 'the host still updates after rollbacks' {
        Guest stop
        Update-Host update.closure $paths.new
        Assert-Version 2
        Restart-Wsl; Start-Distro $distro sandbox; Guest verify
    }
}
Write-Host '::endgroup::'
Write-Host "Failed checks: $($failures.Count)"
exit [int]($failures.Count -gt 0)
