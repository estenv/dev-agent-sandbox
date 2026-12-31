#!/usr/bin/env bash
# A real sandbox with a synthetic image, used through the native macOS launcher: egress policy,
# shell, SSH, SFTP, upload, forwarding, browser sign-in, backup and a stopped machine.
# It clicks Allow in the approval dialog and opens the default browser, so use a disposable Mac.
set -euo pipefail
tests=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
printf '== start the machine\n'
python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import sandbox; sandbox.check_prerequisites()' \
    "$tests/../scripts"
export CONTAINER_CONNECTION=openshell-dev-sb
# shellcheck source=tests/lifecycle/lib.sh
. "$tests/lifecycle/lib.sh" mac

sandbox() { /bin/bash "$repo/sandbox" "$@"; }
step() { printf '\n== [%ss] %s\n' "$SECONDS" "$*"; }

step create
base_image=$(sed -n 's/^FROM \(docker\.io\/library\/ubuntu:[^ ]*@sha256:[0-9a-f]*\)$/\1/p' "$repo/images/dev/Dockerfile")
podman build --quiet --tag localhost/openshell-dev-sb-light:test --build-arg BASE_IMAGE="$base_image" \
    "$tests/lifecycle/synthetic" >/dev/null
create mac --image localhost/openshell-dev-sb-light:test
alias=$(awk '/^Host / {print $2}' "$(state_dir mac)/ssh_config")
connect() { ssh -T -F "$(state_dir mac)/ssh_config" "$alias" "$@"; }

step egress policy and a grant
python3 -B "$tests/lifecycle/light_probes.py" mac baseline
sandbox upgrade policy --name mac --option-dir "$tests/lifecycle/upgrade-options" --no-defaults \
    --options upgrade-grant >/dev/null
python3 -B "$tests/lifecycle/light_probes.py" mac grant

step shell on a terminal
python3 - "$repo/sandbox" <<'PY'
import os
import pty
import select
import sys
import time

pid, terminal = pty.fork()
if pid == 0:
    os.execv("/bin/bash", ["bash", sys.argv[1], "shell", "mac"])
os.write(terminal, b'test -t 0 && echo "SHELL_$(uname -s)_$(id -u)"; exit\n')
output, deadline = b"", time.monotonic() + 60
while time.monotonic() < deadline:
    if select.select([terminal], [], [], 1)[0]:
        try:
            chunk = os.read(terminal, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
else:
    sys.exit(f"The shell did not exit: {output!r}")
status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
print(output.decode(errors="replace"))
if status or b"SHELL_Linux_10001" not in output:
    sys.exit(f"The shell exited {status}")
PY

step Landlock in the machine kernel
connect 'test -k /run/lock && test ! -e /run/lock/probe && ! touch /run/lock/probe 2>/dev/null'

step SSH and SFTP through the generated config
[[ $(echo 'echo "editor-$(uname -s)" #' | connect sh) == editor-Linux ]]
printf 'sftp-ok\n' > "$DEV_SB_STATE/sftp.txt"
printf 'put %s /sandbox/sftp.txt\n' "$DEV_SB_STATE/sftp.txt" |
    sftp -q -b - -F "$(state_dir mac)/ssh_config" "$alias" >/dev/null
[[ $(connect cat /sandbox/sftp.txt) == sftp-ok ]]

step upload with macOS metadata
mkdir -p "$DEV_SB_STATE/upload/nested dir"
printf 'uploaded\n' > "$DEV_SB_STATE/upload/nested dir/file.txt"
xattr -w com.apple.metadata:test value "$DEV_SB_STATE/upload/nested dir/file.txt"
sandbox upload --name mac "$DEV_SB_STATE/upload"
connect 'cat "/sandbox/upload/nested dir/file.txt"; find /sandbox/upload -type f; stat -c %u /sandbox/upload' |
    diff - <(printf 'uploaded\n/sandbox/upload/nested dir/file.txt\n10001\n')

step forward to the Mac
connect 'mkdir /sandbox/www; echo from-sandbox > /sandbox/www/index.html
    setsid python3 -m http.server --bind 127.0.0.1 --directory /sandbox/www 8765 </dev/null >/dev/null 2>&1 &'
sandbox forward --name mac 8765
check_forward mac 8765
url=$(sandbox forward --name mac --list | sed -n 's/^\(http:[^ ]*\) -> mac:8765 .*/\1/p')
[[ $(curl -fsS --noproxy '*' "$url/") == from-sandbox ]]

step browser sign-in with a callback
browser_ready() {
    local output
    output=$(sandbox browser status --name mac) && grep -Fq 'service running' <<< "$output"
}
retry 60 browser_ready
osascript -e 'tell application "System Events"
    repeat 300 times
        repeat with dialog in (processes whose name is "osascript")
            if exists button "Allow" of window "OpenShell browser sign-in" of dialog then
                click button "Allow" of window "OpenShell browser sign-in" of dialog
                return "clicked"
            end if
        end repeat
        delay 0.2
    end repeat
end tell' &
click=$!
# The sandbox tool opens its own callback address, so the Mac browser must reach it through the forward.
connect python3 - <<'PY' | tee "$DEV_SB_STATE/callback"
import http.server
import os
import subprocess
import sys

paths = []


class Callback(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        paths.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


with http.server.HTTPServer(("127.0.0.1", 8799), Callback) as server:
    server.timeout = 60
    subprocess.run([os.environ["BROWSER"], "http://127.0.0.1:8799/callback?code=synthetic"], check=True)
    for _ in range(3):  # Safari may ask for an icon first.
        if "/callback?code=synthetic" not in paths:
            server.handle_request()
print(*paths)
sys.exit("/callback?code=synthetic" not in paths)
PY
wait "$click"
grep -Fq '/callback?code=synthetic' "$DEV_SB_STATE/callback"

step stop and back up
sandbox stop mac
sandbox status mac | grep -F 'gateway=stopped  workload=stopped'
if curl -s --max-time 3 "$url/" >/dev/null; then echo 'The forward outlived its sandbox' >&2; exit 1; fi
sandbox backup --name mac "$DEV_SB_STATE/mac.tar.gz"
[[ $(tar -xOzf "$DEV_SB_STATE/mac.tar.gz" ./sftp.txt) == sftp-ok ]]

step "stop the machine, then connect with SSH as an editor would"
sandbox stop --machine
expect_failure 'is stopped' sandbox status --details
[[ $(connect cat /sandbox/sftp.txt) == sftp-ok ]]
step reconnected
sandbox status mac | grep -F 'gateway=running  workload=running'

step remove
volumes() { podman volume ls -q --filter "label=openshell.ai/sandbox-id=$1"; }
workload_id=$(manifest mac .workload_id)
[[ -n $(volumes "$workload_id") ]]
sandbox remove mac --delete-workspace
[[ -z $(volumes "$workload_id") && -z $(podman ps -aq) ]]
step passed
