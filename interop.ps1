$env:WSL_UTF8 = '1'
[Console]::InputEncoding = New-Object Text.UTF8Encoding $false
$ssh = "$env:SystemRoot\System32\OpenSSH\ssh.exe"
.\sandbox.ps1 create dev --no-defaults
if ($LASTEXITCODE) { exit 1 }
.\sandbox.ps1 ssh-config --install | Out-Null
$repo = (& wsl.exe -d openshell-dev-sb -u sandbox --cd $PWD.ProviderPath --exec /bin/sandbox-host-run pwd)
foreach ($try in 1..20) {
    & wsl.exe --terminate openshell-dev-sb | Out-Null
    Write-Output "=== cold start $try"
    "echo started #" | & $ssh -T -o BatchMode=yes openshell-dev bash
    if ($LASTEXITCODE) { exit 1 }
    foreach ($wait in 1, 12) {
        Start-Sleep $wait
        & wsl.exe -d openshell-dev-sb -u sandbox --cd / --exec /bin/sandbox-host-run bash "$repo/interop.sh" "after $wait s"
    }
    Write-Output ('windows: ' + ((Get-CimInstance Win32_Process -Filter "Name like 'wsl%'" | ForEach-Object { "$($_.Name)[$($_.ProcessId)] $($_.CommandLine)" }) -join ' | '))
}
exit 0
