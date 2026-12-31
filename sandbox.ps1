$ErrorActionPreference = 'Stop'
# PowerShell parses an unquoted a,b as an array. Restore the text the user typed.
$args = @($args | ForEach-Object { if ($_ -is [array]) { $_ -join ',' } else { $_ } })
$PSNativeCommandUseErrorActionPreference = $false
$machineName = 'openshell-dev-sb'
# Podman's WSL provider prefixes machine names that do not start with podman-.
$distribution = "podman-$machineName"
# Command groups and read-only commands, shared with scripts/sandbox.py.
$commands = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'scripts\commands.json') | ConvertFrom-Json

if ($args.Count -eq 0 -or $args[0] -cin @('-h', '--help')) {
    $groups = ($commands.groups | ForEach-Object { '{0,-14}{1}' -f $_[0], ($_[1] -join '  ') }) -join "`n"
    Write-Output @"
Usage: .\sandbox.ps1 COMMAND [ARG ...]

Install Podman 6 or later for Windows with its WSL 2 backend, then run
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
        Write-Output 'Prepare and check the dedicated Podman WSL 2 machine.'
        return
    }
    Write-Output "For full options, run .\sandbox.ps1 $command --help once the sandbox machine is running."
}

# Refuse a Podman client without the machine flags used below. Let Podman itself judge unreadable output.
function Assert-PodmanClient([string]$program) {
    # Unlike "podman version", "podman --version" never contacts the machine.
    $output = (& $program --version) -join "`n"
    if ($output -match '(?m)^podman\S* version v?([0-5]\.\S+)') {
        throw "Creating or starting the $machineName Podman machine requires Podman 6 or later, but Podman $($Matches[1]) is installed. Update Podman, then retry."
    }
}

$commandHelp = $args.Count -ge 2 -and ($args -ccontains '-h' -or $args -ccontains '--help')
if ($commandHelp -and $args[0] -ceq 'setup') { Show-LocalHelp 'setup'; exit 0 }
$oldProvider = $env:CONTAINERS_MACHINE_PROVIDER
$oldWslEnv = $env:WSLENV
$oldRequest = $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST
$response = $null
$readOnly = Test-ReadOnly $args
try {
    if (!$commandHelp -and $args[0] -ceq 'stop' -and $args -ccontains '--machine') {
        throw 'stop --machine is available only on macOS. Use .\sandbox.ps1 stop [NAME] to stop a sandbox on Windows.'
    }
    $podman = Get-Command podman.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $wsl = Get-Command wsl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$podman -or !$wsl) {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        throw 'Install Podman 6 or later for Windows with its WSL 2 backend, then reopen PowerShell and retry.'
    }
    if ($PWD.Provider.Name -ne 'FileSystem') {
        throw 'Run the launcher from a Windows filesystem directory.'
    }

    $env:CONTAINERS_MACHINE_PROVIDER = 'wsl'
    $machinesJson = & $podman.Source machine list --format json
    if ($LASTEXITCODE -ne 0) { throw 'Could not list Podman WSL machines.' }
    $machines = ConvertFrom-Json -InputObject ($machinesJson -join "`n")
    $machine = $machines | Where-Object Name -CEQ $machineName
    if (!$machine) {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        if ($readOnly) { throw "No sandbox machine exists yet. Run .\sandbox.ps1 create to make your first sandbox." }
        Assert-PodmanClient $podman.Source
        Write-Host "Creating the dedicated Podman machine '$machineName'. This may take a few minutes."
        & $podman.Source machine init --provider wsl --rootful=false --update-connection=false $machineName
        if ($LASTEXITCODE -ne 0) {
            throw 'Could not create the sandbox machine. Complete Podman Windows/WSL 2 setup and retry.'
        }
    }

    for ($attempt = 0; ; $attempt++) {
        $machineJson = & $podman.Source machine inspect $machineName
        if ($LASTEXITCODE -ne 0) { throw "Could not inspect '$machineName'." }
        $machine = (ConvertFrom-Json -InputObject ($machineJson -join "`n"))[0]
        if ($machine.State -ne 'starting') { break }
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        if ($attempt -ge 20) { throw "The '$machineName' machine is still starting. Retry shortly." }
        Start-Sleep -Milliseconds 500
    }
    $guestUser = $machine.SSHConfig.RemoteUsername
    if ($machine.Rootful -or !$guestUser -or $guestUser -eq 'root') {
        throw "The machine '$machineName' must be configured for rootless Podman."
    }
    $diskReport = $args.Count -eq 1 -and $args[0] -ceq 'disk'
    if ($diskReport -or ($args.Count -eq 2 -and $args[0] -ceq 'disk' -and $args[1] -ceq '--cleanup')) {
        $distro = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*' -ErrorAction SilentlyContinue |
            Where-Object DistributionName -CEQ $distribution | Select-Object -First 1
        if ($distro.BasePath) {
            $vhdName = if ($distro.VhdFileName) { $distro.VhdFileName } else { 'ext4.vhdx' }
            $vhd = Get-Item -LiteralPath (Join-Path $distro.BasePath $vhdName) -ErrorAction SilentlyContinue
            if ($vhd) { Write-Output ("Windows virtual disk (${distribution}): {0:F1} GiB" -f ($vhd.Length / 1GB)) }
        }
        if ($diskReport -and $machine.State -ne 'running') {
            Write-Output "The $machineName machine is stopped. Podman usage is available while it is running."
            exit 0
        }
    }
    if ($machine.State -ne 'running') {
        if ($commandHelp) { Show-LocalHelp $args[0]; exit 0 }
        if ($readOnly) { throw "The sandbox machine is stopped, so its sandboxes are stopped. Run .\sandbox.ps1 start to start them." }
        Assert-PodmanClient $podman.Source
        & $podman.Source machine start --no-info --update-connection=false $machineName
        if ($LASTEXITCODE -ne 0) { throw "Could not start '$machineName'." }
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
        & $wsl.Source --distribution $distribution --user $guestUser --cd $PSScriptRoot --exec python3 -B scripts/windows_guest.py
        $result = $LASTEXITCODE
        if ((Get-Item -LiteralPath $response).Length) {
            $handoff = Get-Content -Raw -LiteralPath $response | ConvertFrom-Json
            [IO.File]::WriteAllText($response, '')
            if ($step[0] -ceq '_resume' -and $result -eq 0 -and $handoff.resolved_name -and $steps.Count -gt 1) {
                $steps[1] = [string[]]@('shell', [string]$handoff.resolved_name)
            }
            foreach ($browserId in $handoff.browser_ids) {
                if ($guestUser -notmatch '^[A-Za-z0-9_.-]+$') { throw 'Unexpected Podman machine user name.' }
                $request = ConvertFrom-Json $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST
                $request.args = @('_browser-service', $browserId)
                $request.stage = $false
                $request.read_only = $true
                $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST = ConvertTo-Json -Compress $request
                # Keep a Windows-owned WSL interop session alive independently of
                # this terminal. A guest lock makes repeated starts idempotent.
                $service = [Diagnostics.ProcessStartInfo]::new($wsl.Source, (
                    "--distribution $distribution --user $guestUser --cd `"$PSScriptRoot`" --exec python3 -B scripts/windows_guest.py"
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
    $env:CONTAINERS_MACHINE_PROVIDER = $oldProvider
    $env:WSLENV = $oldWslEnv
    $env:OPEN_SHELL_DEV_SB_WINDOWS_REQUEST = $oldRequest
    if ($response) { Remove-Item -LiteralPath $response -Force -ErrorAction SilentlyContinue }
}
