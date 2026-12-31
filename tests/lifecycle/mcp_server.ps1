# mcp_server.py for Windows without Python: the tools that live-windows.ps1 uses.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding $false
$reader = New-Object System.IO.StreamReader ([Console]::OpenStandardInput()), $utf8
$writer = New-Object System.IO.StreamWriter ([Console]::OpenStandardOutput()), $utf8
$writer.AutoFlush = $true
$children = New-Object System.Collections.ArrayList

function Reply($id, $result) {
    $writer.WriteLine((ConvertTo-Json -InputObject ([ordered]@{ jsonrpc = '2.0'; id = $id; result = $result }) -Depth 10 -Compress))
}

while ($null -ne ($line = $reader.ReadLine())) {
    $message = ConvertFrom-Json -InputObject $line
    switch ($message.method) {
        'initialize' {
            Reply $message.id ([ordered]@{ protocolVersion = $message.params.protocolVersion; capabilities = @{ tools = @{} }
                serverInfo = @{ name = 'test'; version = '1' } })
        }
        'tools/list' {
            Reply $message.id @{ tools = @('echo', 'linger', 'forbidden' | ForEach-Object { @{ name = $_; inputSchema = @{ type = 'object' } } }) }
        }
        'tools/call' {
            $text = switch ($message.params.name) {
                'linger' {
                    $start = New-Object System.Diagnostics.ProcessStartInfo 'powershell.exe', '-NoProfile -Command Start-Sleep 120'
                    $start.UseShellExecute = $false
                    $child = [System.Diagnostics.Process]::Start($start)
                    [void]$children.Add($child)
                    "$PID $($child.Id)"
                }
                default { "$env:FROM_MODULE $($message.params.arguments.text)" }
            }
            Reply $message.id @{ content = @(@{ type = 'text'; text = [string]$text }) }
        }
    }
}

# A server that does not exit when its input ends.
foreach ($child in $children) { $child.WaitForExit() }
