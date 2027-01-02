#!/usr/bin/env bash
# Steps that run in the WSL host as the sandbox user: guest.sh prepare|create|verify|stop|live [ARG...]
set -euo pipefail
source=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
repo=$HOME/repo
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
sandbox() { python3 -B "$repo/scripts/sandbox.py" "$@"; }
remote() {
    sandbox ssh-config dev > "$HOME/dev.ssh"
    ssh -T -F "$HOME/dev.ssh" "$(awk '/^Host / {print $2; exit}' "$HOME/dev.ssh")" "$@"
}

step=$1
shift
sandbox-host-health
case $step in
    prepare)
        mkdir -p "$repo"
        tar -C "$source" --exclude=.git --exclude='*.wsl' --exclude='*.closure' -cf - . | tar -C "$repo" --no-same-permissions -xf -
        ;;
    create)
        sandbox create dev --no-defaults
        remote 'echo kept > /sandbox/marker'
        ;;
    verify)
        sandbox start dev
        sandbox status
        [[ $(remote 'cat /sandbox/marker') == kept ]]
        code=$(remote "curl -s -o /dev/null -w '%{http_code}' --max-time 20 https://example.com/ || true")
        [[ $code == 000 ]] || { echo "unlisted egress returned $code" >&2; exit 1; }
        code=$(remote "curl -s -o /dev/null -w '%{http_code}' --max-time 20 https://pypi.org/simple/sampleproject/ || true")
        [[ $code == 200 ]] || { echo "allowed egress returned $code" >&2; exit 1; }
        echo 'sandbox verified: marker kept, egress policy enforced'
        ;;
    stop) sandbox stop dev ;;
    live)
        mkdir -p "$HOME/.cache/live"
        TMPDIR=$HOME/.cache/live bash "$repo/tests/lifecycle/live.sh" "$@" < /dev/null
        ;;
    *) echo "unknown step: $step" >&2; exit 2 ;;
esac
