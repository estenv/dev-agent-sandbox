$env:WSL_UTF8 = '1'
[Console]::InputEncoding = New-Object Text.UTF8Encoding $false
$ssh = "$env:SystemRoot\System32\OpenSSH\ssh.exe"
.\sandbox.ps1 create dev --no-defaults
if ($LASTEXITCODE) { exit 1 }
.\sandbox.ps1 ssh-config --install | Out-Null
$repo = (& wsl.exe -d openshell-dev-sb -u sandbox --cd $PWD.ProviderPath --exec /bin/sandbox-host-run pwd)
foreach ($try in 1..8) {
    & wsl.exe --terminate openshell-dev-sb | Out-Null
    Write-Output "=== cold start $try"
    "echo started #" | & $ssh -T -o BatchMode=yes openshell-dev bash
    if ($LASTEXITCODE) { exit 1 }
    # Sessions that stay open, as the sign-in test and editors have.
    [IO.File]::WriteAllText("$env:TEMP\hold.sh", "echo held; sleep 90`n")
    $held = foreach ($n in 1..2) {
        Start-Process $ssh "-T -o BatchMode=yes openshell-dev bash" -NoNewWindow -PassThru -RedirectStandardInput "$env:TEMP\hold.sh" -RedirectStandardOutput "$env:TEMP\hold$n.log"
    }
    Start-Sleep 8
    Write-Output "holding: $(Get-Content $env:TEMP\hold1.log) $(Get-Content $env:TEMP\hold2.log)"
    & wsl.exe -d openshell-dev-sb -u sandbox --cd / --exec /bin/sandbox-host-run bash "$repo/interop.sh" "with SSH sessions open"
    $held | Stop-Process -Force
    Start-Sleep 1
    & wsl.exe -d openshell-dev-sb -u sandbox --cd / --exec /bin/sandbox-host-run bash "$repo/interop.sh" "after killing them"
}
exit 0
