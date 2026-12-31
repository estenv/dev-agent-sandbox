$ErrorActionPreference = 'Stop'
$request = ConvertFrom-Json -InputObject ([Console]::ReadLine())

function Write-Status([string]$status) {
    [Console]::WriteLine((@{ status = $status } | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
}

function Test-ExclusiveBind($address, $port) {
    $ip = [Net.IPAddress]::Parse($address)
    $socket = [Net.Sockets.Socket]::new($ip.AddressFamily, 'Stream', 'Tcp')
    try {
        $socket.ExclusiveAddressUse = $true
        $socket.Bind([Net.IPEndPoint]::new($ip, $port))
    } finally {
        $socket.Dispose()
    }
}

# The broker closes stdin when it goes away; don't forward or open for nobody.
# Start watching before the prompt so a disconnect during approval is noticed.
$lease = [Console]::OpenStandardInput().ReadAsync([byte[]]::new(1), 0, 1)

try {
    # Step 1: Confirm with the user before starting any forward or opening the browser.
    # The broker builds the prompt from the URL opened below: origin first, then the full
    # URL wrapped and escaped to printable ASCII. Popup shows it as plain text.
    $message = [string]$request.prompt
    if ($message -cnotmatch '\A[\x20-\x7E\n]{1,4096}\z') {
        Write-Status 'failed'
        return
    }
    $shell = New-Object -ComObject WScript.Shell
    # Yes/No, default No, foreground question.
    $choice = $shell.Popup($message, 35, 'OpenShell browser sign-in', 4 + 32 + 256 + 65536)
    if ($choice -ne 6) {
        Write-Status 'denied'
        return
    }
    if ($lease.IsCompleted) {
        Write-Status 'failed'
        return
    }

    $directory = $null
    $child = $null
    $until = $null
    try {
        # Step 2: If a callback port is requested, start the dual-stack Windows ssh.exe forward.
        if ($request.port) {
            $ssh = Join-Path $env:WINDIR 'System32\OpenSSH\ssh.exe'
            if (!(Test-Path -LiteralPath $ssh)) {
                Write-Status 'no-ssh'
                return
            }
            # Validated again here: the distro name goes into the Windows OpenSSH ProxyCommand.
            if ([string]$request.distro -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._ -]{0,63}\z') {
                Write-Status 'failed'
                return
            }
            $port = [int]$request.port
            $addresses = @('127.0.0.1')
            try {
                Test-ExclusiveBind '127.0.0.1' $port
                if ($request.localhost) {
                    try {
                        Test-ExclusiveBind '::1' $port
                        $addresses += '::1'
                    } catch {
                        $base = $_.Exception.GetBaseException()
                        if ($base -isnot [Net.Sockets.SocketException] -or
                            $base.SocketErrorCode -notin @('AddressFamilyNotSupported', 'AddressNotAvailable')) { throw }
                    }
                }
            } catch {
                Write-Status 'busy'
                return
            }

            $directory = Join-Path ([IO.Path]::GetTempPath()) ('openshell-browser-' + [guid]::NewGuid().ToString('N'))
            [void][IO.Directory]::CreateDirectory($directory)
            $knownHosts = (Join-Path $directory 'known_hosts').Replace('\', '/')
            [IO.File]::WriteAllText($knownHosts, "openshell-browser $($request.key)`n")
            $config = Join-Path $directory 'ssh_config'
            $proxy = (@((Join-Path $env:WINDIR 'System32\wsl.exe'), '--distribution', [string]$request.distro,
                    '--user', $request.user, '--cd', '/', '--exec') + @($request.proxy)) | ForEach-Object {
                # The guest validates these arguments before handing them to OpenSSH.
                $argument = $_.Replace('%', '%%')
                if ($argument.Contains(' ')) { '"' + $argument + '"' } else { $argument }
            }
            [IO.File]::WriteAllText($config, @"
Host openshell-browser
    HostName openshell-browser
    User sandbox
    BatchMode yes
    ConnectTimeout 8
    ServerAliveInterval 10
    ServerAliveCountMax 2
    ExitOnForwardFailure yes
    HostKeyAlgorithms ssh-ed25519
    StrictHostKeyChecking yes
    UserKnownHostsFile "$($knownHosts.Replace('%', '%%'))"
    GlobalKnownHostsFile none
    PubkeyAuthentication no
    ForwardAgent no
    ForwardX11 no
    ProxyCommand $($proxy -join ' ')
"@)
            $target = if ($request.callback_ipv6) { '[::1]' } else { '127.0.0.1' }
            $options = "-N -F `"$config`" -L 127.0.0.1:${port}:${target}:$port"
            if ('::1' -in $addresses) { $options += " -L [::1]:${port}:${target}:$port" }
            $start = [Diagnostics.ProcessStartInfo]::new($ssh, "$options openshell-browser")
            $start.UseShellExecute = $false
            $start.CreateNoWindow = $true
            $start.RedirectStandardError = $true
            $start.RedirectStandardOutput = $true
            $child = [Diagnostics.Process]::Start($start)
            # Drain both pipes without exposing SSH diagnostics on the helper channel.
            $child.BeginOutputReadLine()
            $child.BeginErrorReadLine()
            $until = [Diagnostics.Stopwatch]::StartNew()
            $ready = $false
            do {
                if ($child.HasExited) { break }
                $listeners = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)
                $foreign = @($listeners | Where-Object {
                    $_.OwningProcess -ne $child.Id -and $_.LocalAddress -in ($addresses + @('0.0.0.0', '::'))
                })
                if ($foreign.Count -gt 0) {
                    Write-Status 'busy'
                    return
                }
                $owned = @($listeners | Where-Object { $_.OwningProcess -eq $child.Id } | ForEach-Object LocalAddress)
                $missing = @($addresses | Where-Object { $_ -notin $owned })
                if ($missing.Count -eq 0 -and !$child.HasExited) {
                    $ready = $true
                    break
                }
                Start-Sleep -Milliseconds 100
            } while ($until.Elapsed.TotalSeconds -lt 10)
            if (!$ready) {
                Write-Status 'not-ready'
                return
            }
        }

        if ($lease.IsCompleted) {
            Write-Status 'failed'
            return
        }

        # Step 3: Open the URL in the default Windows browser and notify the guest immediately.
        $launch = [Diagnostics.ProcessStartInfo]::new()
        $launch.FileName = $request.url
        $launch.UseShellExecute = $true
        [void][Diagnostics.Process]::Start($launch)
        Write-Status 'opened'

        # Step 4: If forwarding, keep the listener alive until stdin closes or the hard lease expires.
        if ($child) {
            $leaseSeconds = if ($request.lease_seconds) { [int]$request.lease_seconds } else { 190 }
            while ($until.Elapsed.TotalSeconds -lt $leaseSeconds -and !$child.HasExited -and !$lease.Wait(500)) {}
        }
    } finally {
        if ($child) {
            if (!$child.HasExited) { try { $child.Kill(); $child.WaitForExit() } catch {} }
            $child.Dispose()
        }
        if ($directory -and (Test-Path -LiteralPath $directory)) {
            [IO.Directory]::Delete($directory, $true)
        }
    }
} catch {
    # Never print shell exceptions: the ShellExecute exception can contain the URL.
    Write-Status 'failed'
}
