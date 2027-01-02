# Test the NixOS WSL host on Windows: test.ps1 run | test.ps1 recovery | test.ps1 update
# Expects the build job's files in .\artifacts. Uses only the distros it creates; run it on a disposable machine.
$ErrorActionPreference = 'Stop'
$mode = $args[0]
$distro = 'openshell-dev-sb'
$launcher = Join-Path $PSScriptRoot '..\..\sandbox.ps1'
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
# Use the launcher with one of the releases that the build job made.
function Invoke-Launcher([string]$release) {
    $env:OPEN_SHELL_DEV_SB_HOST_RELEASE = "$artifacts\$release.json"
    & $launcher @args *>&1 | ForEach-Object { Write-Host "  $_"; "$_" } | Out-String
}
function Update-Host([string]$release, [string]$expected) {
    $output = Invoke-Launcher $release setup
    Assert ($LASTEXITCODE -eq 0) "the launcher exited with $LASTEXITCODE"
    Assert ($output.Contains($expected)) "expected '$expected'"
    Invoke-Root 'for _ in {1..30}; do [[ ! -e /var/lib/sandbox-host/previous ]] && exit; sleep 1; done; exit 1'
    Assert ($LASTEXITCODE -eq 0) 'the host did not settle the update'
}
function Restart-Wsl { & wsl.exe --shutdown; Start-Sleep 5 }

& wsl.exe --version
if ($mode -eq 'run') {
    $server = Start-Process python "-m http.server 8123 --bind 127.0.0.1 --directory `"$artifacts`"" -PassThru -WindowStyle Hidden
    $web = Get-Content -Raw "$artifacts\new.json" | ConvertFrom-Json
    $web.image.url = 'http://127.0.0.1:8123/new.wsl'
    $web | ConvertTo-Json | Set-Content "$artifacts\web.json"
    $downloads = "$env:LOCALAPPDATA\$distro\downloads"
    Step 'a damaged download is refused' {
        $sha = $web.image.sha256
        $web.image.sha256 = '0' * 64
        $web | ConvertTo-Json | Set-Content "$artifacts\damaged.json"
        $web.image.sha256 = $sha
        $output = Invoke-Launcher damaged setup
        Assert ($LASTEXITCODE -eq 1) "the launcher exited with $LASTEXITCODE"
        Assert ((& wsl.exe --list --quiet) -cnotcontains $distro) 'a damaged image was imported'
        Assert (!(Test-Path "$downloads\$('0' * 64)")) 'the damaged file was kept'
    }
    # Python's server cannot resume, so this also covers starting again.
    Step 'an interrupted download is completed' {
        $null = New-Item -ItemType Directory -Force $downloads
        Set-Content "$downloads\$($web.image.sha256)" 'partial'
        $null = Invoke-Launcher web setup
        Assert ($LASTEXITCODE -eq 0) "the launcher exited with $LASTEXITCODE"
        Assert (!(Test-Path $downloads)) 'the download was not removed'
    }
    Stop-Process $server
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
    Step 'import the previous release' { $null = Invoke-Launcher old setup; Assert-Version 1; Guest prepare }
    if ($failures.Count) { exit 1 }
    Step 'create a sandbox' {
        $null = Invoke-Launcher old create dev --no-defaults
        Assert ($LASTEXITCODE -eq 0) 'create failed'
        $null = Invoke-Launcher old ssh-config --install
        Assert ($LASTEXITCODE -eq 0) 'could not install the SSH host'
        Guest mark; Guest verify
    }
    if ($failures.Count) { exit 1 }
}
if ($mode -eq 'recovery') {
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
    $null = New-Item -ItemType Directory -Force "$root\peer-copy"
    & wsl.exe --export $peer "$root\peer.tar"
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
}
if ($mode -eq 'update') {
    Step 'an update waits for a running sandbox' {
        $output = Invoke-Launcher new setup
        Assert ($output.Contains('after all sandboxes are stopped')) 'the update was not announced'
        Assert-Version 1; Guest verify
    }
    Step 'an interrupted installation leaves the host as it was' {
        Guest stop
        $env:OPEN_SHELL_DEV_SB_HOST_RELEASE = "$artifacts\new.json"
        $process = Start-Process pwsh "-NoProfile -File `"$launcher`" setup" -PassThru -NoNewWindow
        foreach ($try in 1..120) {
            & wsl.exe -d $distro -u root --cd / --exec /bin/sandbox-host-run pgrep -f 'nix-store --import' | Out-Null
            if ($LASTEXITCODE -eq 0) { break }
            Start-Sleep -Milliseconds 500
        }
        Assert ($LASTEXITCODE -eq 0) 'the installation did not start'
        Start-Sleep 2
        & wsl.exe --terminate $distro
        Assert ($process.WaitForExit(300000)) 'the launcher did not finish'
        Assert-Version 1
    }
    Step 'update to the next release' { Update-Host new 'is up to date'; Assert-Version 2 }
    Step 'Windows OpenSSH starts the updated host' {
        & wsl.exe --terminate $distro
        $marker = 'cat /sandbox/marker #' | & "$env:SystemRoot\System32\OpenSSH\ssh.exe" -T -o BatchMode=yes openshell-dev bash
        Assert (($marker | Select-Object -Last 1) -ceq 'kept') "unexpected answer: $marker"
        Guest verify
    }
    Step 'the update persists' { Restart-Wsl; Start-Distro $distro sandbox; Assert-Version 2; Guest verify }
    Step 'older systems are removed' {
        Invoke-Root 'ls -l /nix/var/nix/profiles; nix-store --verify --check-contents; [[ $(ls -d /nix/var/nix/profiles/system-*-link | wc -l) == 2 ]]'
        Assert ($LASTEXITCODE -eq 0) 'expected the current and the previous system'
    }
    Step 'an unhealthy update rolls back' { Guest stop; Update-Host broken 'did not work'; Assert-Version 2; Guest verify }
    Step 'a failed update is not tried again' {
        Guest stop
        $output = Invoke-Launcher broken setup
        Assert ($LASTEXITCODE -eq 0 -and !$output.Contains('machine update') -and !$output.Contains('Updating')) 'the update was tried or reported again'
    }
    Step 'an unbootable update rolls back' { Update-Host unbootable 'did not work'; Assert-Version 2; Guest verify }
    Step 'the host still updates after rollbacks' {
        Guest stop
        Update-Host next 'is up to date'
        Assert-Version 5
        Restart-Wsl; Start-Distro $distro sandbox; Guest verify
    }
}
Write-Host '::endgroup::'
Write-Host "Failed checks: $($failures.Count)"
exit [int]($failures.Count -gt 0)
