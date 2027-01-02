# Runs an MCP server for mcp_relay.py in a job object. The relay can only end the process it started, and
# Windows leaves that process's children running. When this script ends, so does every process in the job.
param([Parameter(Mandatory)][string]$Request)
$ErrorActionPreference = 'Stop'
Add-Type -Namespace OpenShellDevSb -Name Job -MemberDefinition @'
[StructLayout(LayoutKind.Sequential)]
public struct Limits {
    public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
    public uint LimitFlags;
    public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
    public uint ActiveProcessLimit;
    public UIntPtr Affinity;
    public uint PriorityClass, SchedulingClass;
    public ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WriteBytes, OtherBytes;
    public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
}
[DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr CreateJobObjectW(IntPtr security, IntPtr name);
[DllImport("kernel32.dll", SetLastError = true)] static extern bool SetInformationJobObject(IntPtr job, int kind, ref Limits limits, int size);
[DllImport("kernel32.dll", SetLastError = true)] static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
[DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();

// The handle stays open, so the job closes when this process ends.
public static void Enter() {
    var job = CreateJobObjectW(IntPtr.Zero, IntPtr.Zero);
    var limits = new Limits { LimitFlags = 0x2000 }; // Kill on job close.
    if (job == IntPtr.Zero || !SetInformationJobObject(job, 9, ref limits, Marshal.SizeOf(limits))
        || !AssignProcessToJobObject(job, GetCurrentProcess()))
        throw new System.ComponentModel.Win32Exception();
}
'@
[OpenShellDevSb.Job]::Enter()
$settings = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Request)) | ConvertFrom-Json

# A process started from WSL can have the environment from when the sandbox machine started. Read the user's
# current variables and search path, so newly installed programs and changed settings work.
foreach ($variable in [Environment]::GetEnvironmentVariables('User').GetEnumerator()) {
    if ($variable.Key -ne 'Path') { [Environment]::SetEnvironmentVariable($variable.Key, $variable.Value) }
}
$env:Path = @([Environment]::GetEnvironmentVariable('Path', 'Machine'), [Environment]::GetEnvironmentVariable('Path', 'User')) -join ';'
foreach ($variable in $settings.env.PSObject.Properties) { [Environment]::SetEnvironmentVariable($variable.Name, $variable.Value) }

# cmd.exe finds batch files such as npx.cmd.
$start = New-Object System.Diagnostics.ProcessStartInfo 'cmd.exe', "/d /s /c `"$($settings.command)`""
$start.UseShellExecute = $false
$start.WorkingDirectory = $env:USERPROFILE
$process = [System.Diagnostics.Process]::Start($start)
$process.WaitForExit()
exit $process.ExitCode
