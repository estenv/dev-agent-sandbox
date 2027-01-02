# Which interop sockets accept a connection, and which of them can really start a Windows program?
echo "-- $1, own socket ${WSL_INTEROP##*/}"
for p in $(pgrep -f 'sandbox.py _|sleep infinity'); do
    echo "   worker $p $(tr '\0' ' ' < /proc/$p/cmdline | cut -c1-90) -> $(tr '\0' '\n' < /proc/$p/environ | grep '^WSL_INTEROP=')"
done
for p in $(pgrep -f '_ssh-proxy|ssh-proxy'); do echo "   proxy $p $(tr '\0' '\n' < /proc/$p/environ 2>/dev/null | grep '^WSL_INTEROP=')"; done
for s in /run/WSL/*_interop; do
    python3 - "$s" <<'PY'
import os, socket, subprocess, sys, time
path = sys.argv[1]
probe = socket.socket(socket.AF_UNIX)
try:
    probe.connect(path); state = "connects"
except OSError as error:
    state = f"refused ({error.strerror})"
probe.close()
began = time.monotonic()
try:
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", "[Console]::ReadLine()"], env={**os.environ, "WSL_INTEROP": path}, input=b"ok\n", capture_output=True, timeout=20)
    out = f"rc={r.returncode} out={r.stdout.strip()!r} err={r.stderr.strip()[:200]!r}"
except subprocess.TimeoutExpired:
    out = "TIMEOUT"
flag = "" if (state == "connects") <= ("b'ok'" in out) else "  <== MISMATCH"
print(f"   {os.path.basename(path)}: {state}; {out} {time.monotonic() - began:.1f}s{flag}")
PY
done
ps -eo pid,ppid,sid,args | grep -E '[/]init|[R]elay|[S]essionLeader' | sed 's/^/   /' | head -20
