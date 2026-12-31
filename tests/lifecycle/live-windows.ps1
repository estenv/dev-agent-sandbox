# Windows-host live test: Windows PowerShell -> sandbox.ps1 -> the dedicated WSL Podman machine.
# Follows a Windows developer: the development image, real toolchains and package restores, OpenSSH, uploads,
# forwards, modules, an interactive shell, browser sign-in, a restart, backup, restore, upgrade, revert and removal. The modules are fixtures.
# Requires Podman for Windows and a signed-in desktop. Uses two disposable sandboxes, installs the launcher's
# SSH include, answers the approval dialogs, opens the default browser and a console window, and leaves
# everything in place for investigation when it fails.
# The machine stop check runs only when this script created the machine.
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$launcher = Join-Path $repo 'sandbox.ps1'
$openssh = Join-Path $env:SystemRoot 'System32\OpenSSH'
$name = 'win-check'
$restored = 'win-restored'
$sshAlias = "openshell-$name"
$machineName = 'openshell-dev-sb'
$distribution = "podman-$machineName"
$options = Join-Path $repo 'tests\lifecycle\upgrade-options'
$sshDir = Join-Path $env:USERPROFILE '.ssh\openshell-dev-sb'
$localPort = 18080
$forwardUrl = "http://127.0.0.1:$localPort/marker.txt"
$env:CONTAINERS_MACHINE_PROVIDER = 'wsl'
$env:WSL_UTF8 = '1'
# Windows PowerShell writes a byte order mark to native stdin when the console uses UTF-8, as on GitHub runners.
[Console]::InputEncoding = New-Object Text.UTF8Encoding $false
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$total = [Diagnostics.Stopwatch]::StartNew()
$lap = [Diagnostics.Stopwatch]::StartNew()

function Complete-Step([string]$title) {
    Write-Host ('ok {0} ({1:F1}s)' -f $title, $lap.Elapsed.TotalSeconds)
    $lap.Restart()
}
function Assert([bool]$condition, [string]$message) { if (!$condition) { throw "FAILED: $message" } }
# Echo the output of a native command or the launcher, return it as one string and check its exit status.
function Invoke-Checked([scriptblock]$command) {
    $lines = @(& $command | ForEach-Object { Write-Host "  $_"; "$_" })
    Assert ($LASTEXITCODE -eq 0) "exit $LASTEXITCODE from: $command"
    $lines -join "`n"
}
# Run one line of Bash over stdin, so no Windows quoting applies. The comment absorbs PowerShell's CR.
function Invoke-Remote([string]$line, [string]$target = $sshAlias) {
    Invoke-Checked { "$line #" | & "$openssh\ssh.exe" -T -o BatchMode=yes $target bash }
}
function Get-Sha256([string]$path) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash.ToLowerInvariant() }
function Get-Url([string]$url) {
    try { (Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 $url).Content.Trim() } catch { '' }
}
# A new listener in WSL can take a moment to become reachable from Windows.
function Wait-Marker([string]$url) {
    for ($try = 0; $try -lt 20; $try++) {
        if ((Get-Url $url) -ceq 'from-windows') { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}
# Wait for the approval dialog, check its text and press one of its buttons. Control IDs do not depend on the language.
function Complete-Approval([string]$button) {
    $title = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::NameProperty), 'OpenShell browser sign-in'
    $id = New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::AutomationIdProperty), $button
    for ($try = 0; $try -lt 120; $try++) {
        $dialog = [Windows.Automation.AutomationElement]::RootElement.FindFirst('Children', $title)
        $control = if ($dialog) { $dialog.FindFirst('Descendants', $id) }
        if ($control) {
            $text = @($dialog.FindAll('Descendants', [Windows.Automation.Condition]::TrueCondition) | ForEach-Object { $_.Current.Name }) -join "`n"
            Assert ($text -match "Open http://127\.0\.0\.1:8799 in your Windows browser for sandbox '$name'\?") "unexpected approval dialog: $text"
            $control.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
            return
        }
        Start-Sleep -Milliseconds 500
    }
    throw 'FAILED: the approval dialog did not appear'
}
# A sandbox tool asks for the Windows browser twice: refused, then approved.
function Test-SignIn {
    for ($try = 0; $try -lt 20; $try++) {
        if ((Invoke-Checked { & $launcher browser status --name $name }) -match 'service running') { break }
        Start-Sleep -Seconds 1
    }
    Assert ($try -lt 20) 'the browser service did not start'
    # A sandbox tool opens its own callback address, so the Windows browser must reach it through the forward.
    [IO.File]::WriteAllText("$work\sign-in.sh", @'
mkdir -p /sandbox/www && cd /sandbox/www && echo signed-in > callback
python3 -m http.server 8799 --bind 127.0.0.1 2> ../callback.log &
trap "kill $!" EXIT
url='http://127.0.0.1:8799/callback?code=synthetic'
"$BROWSER" "$url" 2>&1 && exit 1
if grep callback ../callback.log; then exit 2; fi
sleep 3  # Requests are rate limited.
"$BROWSER" "$url" 2>&1 || exit 3
for _ in $(seq 60); do
    if grep -F 'GET /callback?code=synthetic' ../callback.log; then exit; fi
    sleep 0.5
done
exit 4
'@)
    $tool = Start-Process "$openssh\ssh.exe" "-T -o BatchMode=yes $sshAlias bash" -NoNewWindow -PassThru `
        -RedirectStandardInput "$work\sign-in.sh" -RedirectStandardOutput "$work\sign-in.log"
    $null = $tool.Handle  # Windows PowerShell loses the exit code otherwise.
    try {
        Complete-Approval 7  # No
        Complete-Approval 6  # Yes
        Assert ($tool.WaitForExit(60000)) 'browser sign-in did not finish'
    } finally {
        Get-Content "$work\sign-in.log" | ForEach-Object { Write-Host "  $_" }
    }
    Assert ($tool.ExitCode -eq 0) "browser sign-in failed at step $($tool.ExitCode)"
    Assert ((Get-Content -Raw "$work\sign-in.log") -match 'Windows did not approve') 'a denied request was not reported'
}

# An agent's call to a module's MCP server, which runs on Windows.
function Invoke-McpTool([string]$tool, [string]$arguments = '{}') {
    for ($try = 0; $try -lt 30; $try++) {
        if ((Invoke-Checked { & $launcher status $name }) -match 'host-mcp=ready') { break }
        Start-Sleep -Seconds 1
    }
    Assert ($try -lt 30) 'the relay for host MCP servers did not connect'
    Invoke-Remote "python3 /sandbox/mcp_client.py win-mcp $tool '$arguments'"
}

Write-Host "PowerShell $($PSVersionTable.PSVersion)"
$machines = @((& podman.exe machine list --format json) -join "`n" | ConvertFrom-Json | ForEach-Object { $_ })
$fresh = !($machines | Where-Object Name -CEQ $machineName)
if ($fresh) {
    & $launcher status
    Assert ($LASTEXITCODE -eq 1) 'status without a machine should fail'
    Assert ("$(& podman.exe machine list --format json)" -notlike "*$machineName*") 'status created a machine'
    Complete-Step 'inspection does not create the machine'
}

$null = Invoke-Checked { & $launcher setup }
Complete-Step 'setup'

$machine = ((& podman.exe machine inspect $machineName) -join "`n" | ConvertFrom-Json)[0]
$guestUser = $machine.SSHConfig.RemoteUsername
Assert ($machine.State -eq 'running' -and !$machine.Rootful -and $guestUser -and $guestUser -ne 'root') 'expected a running rootless machine'
$distros = Invoke-Checked { & wsl.exe --list --verbose }
Assert ($distros -match "(?m)$distribution\s+Running\s+2\s*$") 'expected a running WSL 2 distro'
$guest = Invoke-Checked { & wsl.exe -d $distribution -u $guestUser --cd / --exec printenv WSL_DISTRO_NAME }
Assert ($guest -ceq $distribution) 'unexpected WSL distro'
$backend = Invoke-Checked { & wsl.exe -d $distribution -u $guestUser --cd / --exec podman info --format '{{.Host.Security.Rootless}} {{.Host.ServiceIsRemote}} {{.Host.RemoteSocket.Path}}' }
Assert ($backend -match '^true false .*/run/user/\d+/podman/podman\.sock$') 'expected local rootless Podman in the machine'
Complete-Step 'dedicated backend'

# The modules that the checklist preselects all come from company or local overlays, so without those a user gets
# exactly this sandbox. --no-defaults keeps the result the same with them, and scripts the checklist.
$null = Invoke-Checked { & $launcher create $name --no-defaults --option-dir $options --options fixture-cli,fixture-server }
$status = Invoke-Checked { & $launcher status }
Assert ($status -match "(?m)^$name  gateway=running  workload=running  ssh=$sshAlias  .*keyring=enabled") 'sandbox is not running with a keyring'
Complete-Step 'create'

$null = Invoke-Checked { & $launcher ssh-config --install }
Assert (Test-Path "$sshDir\$sshAlias.conf") 'no Windows SSH config'
Assert ((Invoke-Remote 'echo editor-stdin-ok; id -u') -ceq "editor-stdin-ok`n10001") 'stdin did not reach the sandbox shell'
$argument = Invoke-Checked { & "$openssh\ssh.exe" -T -o BatchMode=yes $sshAlias "printf '%s|' 'two  words' '100%' '`$HOME'" }
Assert ($argument -ceq 'two  words|100%|$HOME|') 'SSH command arguments changed'

$work = Join-Path ([IO.Path]::GetTempPath()) "openshell windows $PID"
$folder = Join-Path $work 'my folder'
$null = New-Item -ItemType Directory "$folder\nested dir", "$work\back up"
$bytes = New-Object byte[] (2MB)
(New-Object Random 1).NextBytes($bytes)
$payload = Join-Path $folder "nested dir\caf$([char]0xE9) data.bin"
[IO.File]::WriteAllBytes($payload, $bytes)
[IO.File]::WriteAllText("$folder\marker.txt", "from-windows`n")
[IO.File]::WriteAllBytes("$work\payload.bin", $bytes)
$hash = Get-Sha256 $payload
# cmd redirects raw bytes; PowerShell pipelines re-encode them.
$streamed = Invoke-Checked { & cmd.exe /d /c "`"$openssh\ssh.exe`" -T -o BatchMode=yes $sshAlias sha256sum < `"$work\payload.bin`"" }
Assert ($streamed -match "^$hash ") 'binary stdin was altered or truncated'
Complete-Step 'Windows OpenSSH'

Set-Content -Encoding Ascii "$work\batch.txt" @('put "payload.bin" "/sandbox/sftp file.bin"', 'get "/sandbox/sftp file.bin" "read back.bin"')
Push-Location $work
try {
    $null = Invoke-Checked { & "$openssh\sftp.exe" -b batch.txt $sshAlias }
    Assert ((Get-Sha256 "$work\read back.bin") -ceq $hash) 'sftp read back different bytes'
    Complete-Step 'sftp'

    $null = Invoke-Checked { & $launcher upload '.\my folder' --name $name }
    # Literal quotes and commas are what PowerShell versions pass to native programs differently.
    $null = Invoke-Checked { & $launcher upload "$folder\marker.txt" '/sandbox/a "b" c,d.txt' --name $name }
    [IO.File]::WriteAllText("$work\pwsh.ps1", "& '$launcher' upload '.\my folder\marker.txt' '/sandbox/e `"f`" g,h.txt' --name $name`nexit `$LASTEXITCODE")
    $shell = 'pwsh.exe'
    if (!(Get-Command $shell -ErrorAction SilentlyContinue)) {
        Write-Host 'PowerShell 7 is not installed; repeating its upload with Windows PowerShell.'
        $shell = 'powershell.exe'
    }
    $null = Invoke-Checked { & $shell -NoProfile -ExecutionPolicy Bypass -File "$work\pwsh.ps1" }
    $null = Invoke-Checked { & $launcher upload "$repo\tests\development" --name $name }
    # Each SSH connection costs several seconds, so check every upload and start the forward's server in one.
    $uploaded = (Invoke-Remote ("cd /sandbox; cat 'my folder/marker.txt' 'a `"b`" c,d.txt' 'e `"f`" g,h.txt'; " +
        "cat 'my folder/nested dir/'* | sha256sum; sha256sum < 'sftp file.bin'; ls 'my folder/nested dir' | od -An -tx1 | tr -d ' \n'; " +
        "cd 'my folder' && (setsid python3 -m http.server 8000 --bind 127.0.0.1 >/dev/null 2>&1 </dev/null &)")) -split "`n"
    Assert ("$($uploaded[0..2])" -ceq 'from-windows from-windows from-windows') 'an uploaded text file or its destination differs'
    Assert ("$($uploaded[3..4])" -ceq "$hash  - $hash  -") 'an uploaded or sftp binary file differs'
    Assert ($uploaded[5] -ceq '636166c3a920646174612e62696e0a') 'a non-ASCII file name differs'
    Complete-Step 'upload'

    $null = Invoke-Remote 'cd /sandbox && sh development/run.sh && sh development/packages.sh'
    Assert ((Invoke-Remote 'printf windows-secret | secret-tool store --label=Test key win-check; fixture-cli') -ceq 'installed') 'the keyring or the module command failed'
    Complete-Step 'development'

    $served = Invoke-Checked { & $launcher serve fixture-server --name $name }
    $servedUrl = [regex]::Match($served, 'http://127\.0\.0\.1:\d+').Value + '/my%20folder/marker.txt'
    Assert (Wait-Marker $servedUrl) 'the module server is not reachable from Windows'
    $probe = "curl -s -o /dev/null -w '%{http_code}\n' --max-time 20 https://example.com/ || true"
    Assert ((Invoke-Remote $probe) -ceq '000') 'an unlisted destination was reachable'
    for ($try = 0; $try -lt 5; $try++) {
        $denied = Invoke-Checked { & $launcher logs $name --denied }
        if ($denied -match '/usr/bin/curl\(\d+\) -> example\.com:443') { break }
        Start-Sleep -Seconds 1
    }
    Assert ($try -lt 5) 'the policy did not log the denied destination'
    $null = Invoke-Checked { & $launcher upgrade policy --name $name --option-dir $options --options upgrade-grant }
    Assert ((Invoke-Remote $probe) -ceq '200') 'the module grant does not work'
    Complete-Step 'modules'

    $null = New-Item -ItemType Directory "$work\mcp modules\win-mcp"
    [IO.File]::WriteAllText("$work\mcp modules\win-mcp\option.json", (ConvertTo-Json -Depth 5 @{
        id = 'win-mcp'; label = 'Windows MCP server'; help = 'A server for this test.'
        host_mcp = @{ 'win-mcp' = @{
            command = @('powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "$repo\tests\lifecycle\mcp_server.ps1")
            tools = @('echo', 'linger'); env = @{ FROM_MODULE = 'two  words' } } } }))
    $null = Invoke-Checked { & $launcher upload "$repo\tests\lifecycle\mcp_client.py" --name $name }
    $null = Invoke-Checked { & $launcher upgrade policy --name $name --option-dir $options --option-dir '.\mcp modules' --options win-mcp }
    Assert ((Invoke-McpTool echo '{"text": "bl\u00e5"}') -match '^two  words bl\S+$') 'the MCP server on Windows did not answer'
    Assert ((Invoke-McpTool forbidden) -match 'does not allow') 'a tool that the module leaves out was called'
    $processes = (Invoke-McpTool linger) -split ' '
    Assert ($processes.Count -eq 2) 'the MCP server did not report its processes'
    for ($try = 0; $try -lt 30; $try++) {
        if (!(Get-Process -Id $processes -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Seconds 1
    }
    Assert ($try -lt 30) 'an MCP server process outlived its client'
    Assert ((Invoke-Checked { & $launcher logs $name --mcp }) -match 'refused  .*forbidden') 'a refused call was not logged'
    Complete-Step 'MCP server on Windows'

    Test-SignIn
    Complete-Step 'browser sign-in'

    # A shell needs a real console. The command is typed until the shell reads it, because starting it consumes input.
    [IO.File]::WriteAllText("$work\console.ps1", @"
Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Threading;
public static class Keyboard {
    [StructLayout(LayoutKind.Explicit, Size = 20)] struct Key {  // INPUT_RECORD
        [FieldOffset(0)] public short Type; [FieldOffset(4)] public int Down;
        [FieldOffset(8)] public short Repeat; [FieldOffset(14)] public short Character;
    }
    [DllImport("kernel32")] static extern IntPtr GetStdHandle(int id);
    [DllImport("kernel32")] static extern bool WriteConsoleInputW(IntPtr input, Key[] keys, int count, out int written);
    public static void Type(string text) {
        var keys = Array.ConvertAll(text.ToCharArray(), c => new Key { Type = 1, Down = 1, Repeat = 1, Character = (short)c });
        int written;
        new Thread(() => { while (true) { Thread.Sleep(4000); WriteConsoleInputW(GetStdHandle(-10), keys, keys.Length, out written); } }) { IsBackground = true }.Start();
    }
}
'@
[Keyboard]::Type("test -t 0 && stty size > /sandbox/shell.txt && exit``r")
& '$launcher' shell $name
exit `$LASTEXITCODE
"@)
    $console = Start-Process powershell.exe "-NoProfile -ExecutionPolicy Bypass -File `"$work\console.ps1`"" -PassThru
    $null = $console.Handle
    Assert ($console.WaitForExit(90000)) 'the interactive shell did not exit'
    Assert ($console.ExitCode -eq 0) "the interactive shell exited with $($console.ExitCode)"
    Assert ((Invoke-Remote 'cat /sandbox/shell.txt') -match '^[1-9]\d* [1-9]\d*$') 'the shell had no terminal size'
    Complete-Step 'interactive shell'

    $null = Invoke-Checked { & $launcher forward "${localPort}:8000" --name $name }
    Assert (Wait-Marker $forwardUrl) 'forward is not reachable from Windows'
    Assert ((Invoke-Checked { & $launcher forward --list --name $name }) -match "127\.0\.0\.1:$localPort ") 'forward is not listed'
    Complete-Step 'forward'

    $null = Invoke-Checked { & $launcher stop $name }
    Assert ((Invoke-Checked { & $launcher status }) -match "(?m)^$name  gateway=\S+  workload=(stopped|exited)") 'sandbox did not stop'
    Assert ((Get-Url $forwardUrl) -ceq '') 'forward outlived the sandbox'
    Complete-Step 'stop'
} finally {
    Pop-Location
}

if ($fresh) {
    # As after a Windows reboot: inspection leaves the machine stopped and SSH brings everything back.
    $null = Invoke-Checked { & podman.exe machine stop $machineName }
    & $launcher status
    Assert ($LASTEXITCODE -eq 1) 'status with a stopped machine should fail'
    Assert (((& podman.exe machine inspect $machineName) -join "`n" | ConvertFrom-Json)[0].State -eq 'stopped') 'status started the machine'
    Complete-Step 'machine stop'
}
Assert ((Invoke-Remote "cat '/sandbox/my folder/marker.txt'; secret-tool lookup key win-check") -ceq "from-windows`nwindows-secret") 'SSH did not start the sandbox with its files and keyring'
Assert (Wait-Marker $servedUrl) 'the module server did not restart with the sandbox'
Complete-Step 'start over SSH'
# SSH started the browser service without a Windows launcher command, as an editor does.
Test-SignIn
Complete-Step 'browser sign-in after SSH start'
Assert ((Invoke-McpTool echo) -match '^two  words') 'the MCP server is not reachable after an SSH start'
Complete-Step 'MCP server after SSH start'

Push-Location $work
try {
    $null = Invoke-Checked { & $launcher backup '.\back up\work space.tar.gz' --name $name }
    $null = Invoke-Checked { & "$env:SystemRoot\System32\tar.exe" -xzf 'back up\work space.tar.gz' -C 'back up' './my folder/marker.txt' './sftp file.bin' }
    Assert ((Get-Sha256 "$work\back up\sftp file.bin") -ceq $hash) 'backup differs'
    Complete-Step 'backup'

    $null = Invoke-Checked { & $launcher restore '.\back up\work space.tar.gz' --name $restored --no-defaults }
    Assert ((Invoke-Remote "sha256sum < '/sandbox/sftp file.bin'; secret-tool lookup key win-check" "openshell-$restored") -ceq "$hash  -`nwindows-secret") 'the restored files or keyring differ'
    $null = Invoke-Checked { & $launcher remove $restored --delete-workspace }
    Complete-Step 'restore'
} finally {
    Pop-Location
}

# The replacement takes over the SSH alias with a new host key, and the original gets it back.
$null = Invoke-Checked { & $launcher upgrade --name $name --no-rebuild --option-dir $options --option-dir "$work\mcp modules" --options fixture-cli }
Assert ((Invoke-Checked { & $launcher status $name }) -match 'workload=running .*upgrade=pending') 'the replacement is not running'
Assert ((Invoke-Remote "touch /sandbox/trial; cat '/sandbox/my folder/marker.txt'; secret-tool lookup key win-check") -ceq "from-windows`nwindows-secret") 'the replacement lacks the files or keyring'
Complete-Step 'upgrade'
Test-SignIn
Complete-Step 'browser sign-in after upgrade'
$null = Invoke-Checked { & $launcher upgrade revert --name $name }
Assert ((Invoke-Remote "test ! -e /sandbox/trial && cat '/sandbox/my folder/marker.txt' && secret-tool lookup key win-check") -ceq "from-windows`nwindows-secret") 'revert did not bring back the original'
Complete-Step 'upgrade revert'

$null = Invoke-Checked { & $launcher remove $name --delete-workspace }
Assert (!(Test-Path "$sshDir\$sshAlias.conf")) 'Windows SSH config outlived the sandbox'
Assert ((Invoke-Checked { & $launcher status }) -notmatch "(?m)^$name\s") 'sandbox is still registered'
Complete-Step 'remove'
# WSL can hold a folder it was started from, so a leftover temporary folder is not a failure.
Remove-Item -Recurse -LiteralPath $work -ErrorAction SilentlyContinue
Write-Host ('Windows-host checks passed in {0:F0}s.' -f $total.Elapsed.TotalSeconds)
