$ErrorActionPreference = 'Stop'
# PowerShell parses an unquoted a,b as an array. Restore the text the user typed.
$args = @($args | ForEach-Object { if ($_ -is [array]) { $_ -join ',' } else { $_ } })
$PSNativeCommandUseErrorActionPreference = $false
$distribution = 'openshell-dev-sb'
$guestUser = 'sandbox'
# Command groups and read-only commands, shared with scripts/sandbox.py.
$commands = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'scripts\commands.json') | ConvertFrom-Json

if ($args.Count -eq 0 -or $args[0] -cin @('-h', '--help')) {
    $groups = ($commands.groups | ForEach-Object { '{0,-14}{1}' -f $_[0], ($_[1] -join '  ') }) -join "`n"
    Write-Output @"
Usage: .\sandbox.ps1 COMMAND [ARG ...]

Install WSL 2 (wsl --install --no-distribution), then run
  .\sandbox.ps1 create
  .\sandbox.ps1 shell
Optional: run .\sandbox.ps1 setup to prepare and check the machine separately.

$groups

Omit the name to use the default sandbox. To choose another, use shell NAME
or --name NAME for commands with other operands, such as upload and upgrade.
Use COMMAND --help for command options.
"@
    exit 0
}

# Commands on this path never start the machine or prune launcher snapshots.
# Disk cleanup runs only when the machine is already running.
function Test-ReadOnly([string[]]$argv) {
    if ($argv -ccontains '-h' -or $argv -ccontains '--help') { return $true }
    # Ignore the sandbox name when matching operations, as in sandbox.py.
    $rest = @(for ($i = 1; $i -lt $argv.Count; $i++) {
        if ($argv[$i] -ceq '--') { continue }
        if ($argv[$i] -ceq '--name') { $i++; continue }
        if ($argv[$i] -cnotlike '--name=*') { $argv[$i] }
    })
    foreach ($rule in $commands.read_only) {
        if ($argv[0] -cne $rule.command) { continue }
        if ($rule.PSObject.Properties['empty'] -and $rule.empty -and $rest.Count) { continue }
        $match = $true
        if ($rule.PSObject.Properties['all']) {
            foreach ($word in $rule.all) { if ($rest -cnotcontains $word) { $match = $false } }
        }
        if ($rule.PSObject.Properties['operations']) {
            if (!($rest.Count -gt 0 -and $rule.operations -ccontains $rest[0])) { continue }
        }
        if ($rule.PSObject.Properties['any']) {
            $found = $false
            foreach ($word in $rule.any) { if ($rest -ccontains $word) { $found = $true } }
            if (!$found) { $match = $false }
        }
        if ($match) { return $true }
    }
    return $false
}

function Show-LocalHelp([string]$command) {
    if ($command -cne 'setup' -and !($commands.groups | Where-Object { $_[1] -ccontains $command })) {
        throw "Unknown command '$command'. Run .\sandbox.ps1 --help for available commands."
    }
    $entry = $commands.usage.PSObject.Properties[$command]
    $usage = if ($entry) { $entry.Value } else { "$command [ARG ...]" }
    Write-Output "Usage: .\sandbox.ps1 $usage"
    if ($command -ceq 'setup') {
        Write-Output 'Prepare and check the dedicated WSL 2 machine.'
        return
    }
    Write-Output "For full options, run .\sandbox.ps1 $command --help once the sandbox machine is running."
}

# Names of the registered distros. Older WSL versions ignore WSL_UTF8 and write UTF-16.
function Get-Distribution([string[]]$filter) {
    & $wsl.Source --list --quiet @filter | ForEach-Object { ($_ -replace "`0").Trim() } | Where-Object { $_ }
}

function Invoke-Locked([scriptblock]$body) {
    $mutex = New-Object Threading.Mutex $false, "Local\$distribution-create"
    try {
        try { $null = $mutex.WaitOne() } catch [Threading.AbandonedMutexException] { }
        & $body
    } finally {
        try { $mutex.ReleaseMutex() } catch { }
        $mutex.Dispose()
    }
}

# The machine release that this checkout pins. Tests name another file, which can refer to local files.
function Get-HostRelease {
    $path = $env:OPEN_SHELL_DEV_SB_HOST_RELEASE
    if (!$path) { $path = Join-Path $PSScriptRoot 'spike\nixos-wsl\release.json' }
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { return }
    $release = Get-Content -Raw -LiteralPath $path | ConvertFrom-Json
    foreach ($file in $release.image, $release.update) {
        if ($file.url -cnotlike 'http*') { $file.url = Join-Path (Split-Path (Resolve-Path -LiteralPath $path).ProviderPath) $file.url }
    }
    $release
}

function Get-DownloadFolder { Join-Path (Join-Path $env:LOCALAPPDATA $distribution) 'downloads' }
function Remove-HostDownload { Remove-Item -LiteralPath (Get-DownloadFolder) -Recurse -Force -ErrorAction SilentlyContinue }

# Return the path of a release file whose checksum is correct. An interrupted download resumes.
function Get-HostFile($file) {
    $path = $file.url
    if ($file.url -clike 'http*') {
        $folder = Get-DownloadFolder
        $null = New-Item -ItemType Directory -Force $folder
        $path = Join-Path $folder $file.sha256
        $size = { if (Test-Path -LiteralPath $path) { (Get-Item -LiteralPath $path).Length } else { 0 } }
        $free = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($folder))).AvailableFreeSpace
        if ($free -lt $file.size + 4GB) { throw "The sandbox machine needs $([math]::Ceiling($file.size / 1GB + 4)) GB of free disk space on $([IO.Path]::GetPathRoot($folder))" }
        Write-Host ('Downloading {0:F0} MB.' -f ($file.size / 1MB))
        $curl = @('--fail', '--location', '--connect-timeout', '15', '--retry', '3', '--progress-bar', '--output', $path)
        # curl does not read the Windows proxy settings.
        $proxy = [Net.WebRequest]::GetSystemWebProxy().GetProxy([uri]$file.url)
        if (!$env:HTTPS_PROXY -and $proxy -and $proxy -ne [uri]$file.url) {
            $curl += @('--proxy', $proxy.AbsoluteUri, '--proxy-anyauth', '--proxy-user', ':')
        }
        $have = & $size
        if ($have -gt 0 -and $have -lt $file.size) { & curl.exe @curl --continue-at - $file.url | Out-Host }
        if ((& $size) -ne $file.size) {
            # Nothing to resume, or the server or proxy cannot resume. Keep what a lost connection leaves behind.
            if ($have -eq 0 -or $LASTEXITCODE -in 33, 36 -or (& $size) -gt $file.size) {
                Remove-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
                & curl.exe @curl $file.url | Out-Host
            }
            if ((& $size) -ne $file.size) { throw 'The sandbox machine download did not finish. Check the connection, then retry to continue it.' }
        }
    }
    if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $file.sha256) {
        if ($file.url -clike 'http*') { Remove-Item -LiteralPath $path -Force }
        throw 'The sandbox machine download is damaged. Retry to download it again.'
    }
    $path
}

function New-SandboxMachine {
    $version = (& $wsl.Source --version) -join "`n" -replace "`0"
    if ($LASTEXITCODE -ne 0) { throw 'Install or update WSL with "wsl --install --no-distribution" or "wsl --update", then retry.' }
    # Older versions lack the cgroup support that rootless Podman needs. The label before the version is localized.
    if ($version -match '(\d+\.\d+\.\d+)' -and [version]$Matches[1] -lt [version]'2.5.1') {
        throw "The sandbox requires WSL 2.5.1 or later, but $($Matches[1]) is installed. Run wsl --update, then retry."
    }
    $release = Get-HostRelease
    if (!$release) { throw 'This checkout names no sandbox machine release. Update the checkout, then retry.' }
    Invoke-Locked {
        if ((Get-Distribution) -ccontains $distribution) { return }
        $image = Get-HostFile $release.image
        Write-Host "Creating the dedicated WSL distro '$distribution'. This may take a few minutes."
        $folder = Join-Path (Join-Path $env:LOCALAPPDATA $distribution) 'wsl'
        $null = New-Item -ItemType Directory -Force $folder
        & $wsl.Source --import $distribution $folder $image --version 2 | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the sandbox machine. Check that "wsl --status" works, then retry.' }
        & $wsl.Source --distribution $distribution --user $guestUser --cd / --exec /bin/sandbox-host-run sandbox-host-health | Out-Host
        if ($LASTEXITCODE -ne 0) {
            # It was created above, so it holds no workspaces yet.
            & $wsl.Source --unregister $distribution | Out-Host
            throw 'The new sandbox machine did not start correctly and was removed. Run wsl --shutdown, then retry.'
        }
        Remove-HostDownload
    }
}

# Move the machine to the release that this checkout pins, if that is newer. Never stops a running sandbox.
function Update-SandboxMachine {
    $release = Get-HostRelease
    if (!$release) { return }
    $check = { (& $wsl.Source --distribution $distribution --user $guestUser --cd / --exec /bin/sandbox-host-run sandbox-host-update check $release.version $release.system) | Select-Object -Last 1 }
    $failed = "Sandbox machine update $($release.version) did not work, so the previous version was restored. Your sandboxes are unchanged. It will not be tried again."
    $state = & $check
    if ($state -ceq 'failed') { Write-Warning $failed }
    if ($state -ceq 'busy') { Write-Host "Sandbox machine update $($release.version) is available. It installs with the first command after all sandboxes are stopped." }
    if ($state -cnotin 'ready', 'installed') { return }
    Invoke-Locked {
        if ((& $check) -ceq 'ready') {
            Write-Host "Updating the sandbox machine to version $($release.version). This may take a few minutes."
            $file = Get-HostFile $release.update
            & $wsl.Source --distribution $distribution --user root --cd (Split-Path $file) --exec /bin/sandbox-host-run sandbox-host-update install (Split-Path -Leaf $file) $release.system | Out-Host
            if ($LASTEXITCODE -ne 0) { throw 'The update could not be installed.' }
            Remove-HostDownload
        }
        # Another command may have started a sandbox during the download. Then a later command restarts the machine.
        if ((& $check) -cne 'installed') { return }
        # The second restart returns to the previous system if the new one is unhealthy or cannot start.
        foreach ($boot in 1..3) {
            & $wsl.Source --terminate $distribution | Out-Null
            & $wsl.Source --distribution $distribution --user $guestUser --cd / --exec /bin/sandbox-host-run sandbox-host-health | Out-Host
            if ($LASTEXITCODE -eq 0) { break }
        }
        $state = & $check
        if ($state -ceq 'current') { Write-Host 'The sandbox machine is up to date.' }
        elseif ($state -ceq 'failed') { Write-Warning $failed }
        else { throw 'The sandbox machine did not start correctly after the update.' }
    }
}

$commandHelp = $args.Count -ge 2 -and ($args -ccontains '-h' -or $args -ccontains '--help')
if ($commandHelp -and $args[0] -ceq 'setup') { Show-LocalHelp 'setup'; exit 0 }
$oldUtf8 = $env:WSL_UTF8
$oldWslEnv = $env:WSLENV
$oldRequest = $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST
$response = $null
$readOnly = Test-ReadOnly $args
try {
    if (!$commandHelp -and $args[0] -ceq 'stop' -and $args -ccontains '--machine') {
        throw 'stop --machine is available only on macOS. Use .\sandbox.ps1 stop [NAME] to stop a sandbox on Windows.'
    }
    $wsl = Get-Command wsl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$wsl) {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        throw 'Install WSL 2 with "wsl --install --no-distribution", then retry.'
    }
    if ($PWD.Provider.Name -ne 'FileSystem') {
        throw 'Run the launcher from a Windows filesystem directory.'
    }

    $env:WSL_UTF8 = '1'
    if ((Get-Distribution) -cnotcontains $distribution) {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        if ($readOnly) { throw "No sandbox machine exists yet. Run .\sandbox.ps1 create to make your first sandbox." }
        New-SandboxMachine
    }
    $running = (Get-Distribution '--running') -ccontains $distribution
    $diskReport = $args.Count -eq 1 -and $args[0] -ceq 'disk'
    if ($diskReport -or ($args.Count -eq 2 -and $args[0] -ceq 'disk' -and $args[1] -ceq '--cleanup')) {
        $distro = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*' -ErrorAction SilentlyContinue |
            Where-Object DistributionName -CEQ $distribution | Select-Object -First 1
        if ($distro.BasePath) {
            $vhdName = if ($distro.VhdFileName) { $distro.VhdFileName } else { 'ext4.vhdx' }
            $vhd = Get-Item -LiteralPath (Join-Path $distro.BasePath $vhdName) -ErrorAction SilentlyContinue
            if ($vhd) { Write-Output ("Windows virtual disk (${distribution}): {0:F1} GiB" -f ($vhd.Length / 1GB)) }
        }
        if ($diskReport -and !$running) {
            Write-Output "The sandbox machine is stopped. Podman usage is available while it is running."
            exit 0
        }
    }
    # Any other command starts a stopped distro.
    if (!$running) {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        if ($readOnly) { throw "The sandbox machine is stopped, so its sandboxes are stopped. Run .\sandbox.ps1 start to start them." }
    }
    if (!$readOnly -and !$commandHelp) {
        # An update that cannot be downloaded must not block work.
        try { Update-SandboxMachine } catch { Write-Warning "The sandbox machine was not updated: $($_.Exception.Message)" }
    }

    # A shell that starts its sandbox first runs a separate step, so the browser
    # sign-in services below are already running during the interactive session.
    $steps = [Collections.Generic.List[object]]::new()
    if ($args[0] -ceq 'shell' -and !$readOnly) {
        $steps.Add([string[]](@('_resume') + @($args | Select-Object -Skip 1)))
    }
    $steps.Add([string[]]@($args))
    # Background processes in the machine need the full paths of the Windows CLIs.
    $hostClis = @{ cmd = $env:ComSpec }
    foreach ($cli in @(@('az', 'az.cmd'), @('gh', 'gh.exe'))) {
        $program = Get-Command $cli[1] -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($program) { $hostClis[$cli[0]] = $program.Source }
    }
    $response = [IO.Path]::GetTempFileName()
    $env:WSLENV = (@($oldWslEnv -split ':' | Where-Object {
        $_ -and ($_ -split '/')[0] -ne 'OPEN_SHELL_DEV_SB_WINDOWS_REQUEST'
    }) + @('OPEN_SHELL_DEV_SB_WINDOWS_REQUEST/u')) -join ':'
    for ($index = 0; $index -lt $steps.Count; $index++) {
        $step = $steps[$index]
        # WSLENV carries a structured argument list across both PowerShell versions,
        # including literal quotes, empty arguments, and Windows paths with spaces.
        $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST = @{
            response = $response
            args = @($step | ForEach-Object { [string]$_ })
            cwd = $PWD.ProviderPath
            stage = $true
            read_only = $readOnly
            browser_helper = Join-Path $PSScriptRoot 'scripts\windows_browser.ps1'
            ssh_dir = Join-Path $env:USERPROFILE '.ssh'
            distribution = $distribution
            guest_user = $guestUser
            wsl_exe = $wsl.Source
            host_clis = $hostClis
        } | ConvertTo-Json -Compress
        & $wsl.Source --distribution $distribution --user $guestUser --cd $PSScriptRoot --exec /bin/sandbox-host-run python3 -B scripts/windows_guest.py
        $result = $LASTEXITCODE
        if ((Get-Item -LiteralPath $response).Length) {
            $handoff = Get-Content -Raw -LiteralPath $response | ConvertFrom-Json
            [IO.File]::WriteAllText($response, '')
            if ($step[0] -ceq '_resume' -and $result -eq 0 -and $handoff.resolved_name -and $steps.Count -gt 1) {
                $steps[1] = [string[]]@('shell', [string]$handoff.resolved_name)
            }
            foreach ($browserId in $handoff.browser_ids) {
                $request = ConvertFrom-Json $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST
                $request.args = @('_browser-service', $browserId)
                $request.stage = $false
                $request.read_only = $true
                $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST = ConvertTo-Json -Compress $request
                # Keep a Windows-owned WSL interop session alive independently of
                # this terminal. A guest lock makes repeated starts idempotent.
                $service = [Diagnostics.ProcessStartInfo]::new($wsl.Source, (
                    "--distribution $distribution --user $guestUser --cd `"$PSScriptRoot`" --exec /bin/sandbox-host-run python3 -B scripts/windows_guest.py"
                ))
                $service.UseShellExecute = $false
                $service.CreateNoWindow = $true
                # Give WSL private pipes so it cannot hold the caller's capture open.
                $service.RedirectStandardInput = $true
                $service.RedirectStandardOutput = $true
                $service.RedirectStandardError = $true
                $process = $null
                try {
                    $process = [Diagnostics.Process]::Start($service)
                    $process.StandardInput.Close()
                    $process.BeginOutputReadLine()
                    $process.BeginErrorReadLine()
                    if ($process.WaitForExit(750) -and $process.ExitCode -ne 0) {
                        throw "Worker exited with code $($process.ExitCode)."
                    }
                } catch {
                    [Console]::Error.WriteLine("sandbox: Could not start the Windows browser bridge: $($_.Exception.Message) Run .\sandbox.ps1 browser status to check the sandbox.")
                } finally {
                    if ($process) { $process.Dispose() }
                }
            }
        }
        if ($result -ne 0) { break }
    }
    exit $result
} catch {
    [Console]::Error.WriteLine("sandbox: $($_.Exception.Message)")
    exit 1
} finally {
    $env:WSL_UTF8 = $oldUtf8
    $env:WSLENV = $oldWslEnv
    $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST = $oldRequest
    if ($response) { Remove-Item -LiteralPath $response -Force -ErrorAction SilentlyContinue }
}
