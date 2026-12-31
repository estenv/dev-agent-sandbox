# Shared helpers for the live scripts. Source with a state-directory label:
#   . "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" LABEL
# shellcheck shell=bash
set -euo pipefail
umask 077

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
# A remote Podman VM shares only $HOME at the same path, and the gateway mounts its state.
state_base=${TMPDIR:-/tmp}
podman_remote=$(podman info --format '{{.Host.ServiceIsRemote}}')
if [[ $podman_remote == true ]]; then
    home=$(cd -- "$HOME" && pwd -P)
    case "$(cd -- "$state_base" 2>/dev/null && pwd -P)/" in
        "$home"/*) ;;
        *) state_base=$home/.cache/openshell-dev-sb-tests; mkdir -p -- "$state_base" ;;
    esac
fi
export DEV_SB_STATE
DEV_SB_STATE=$(mktemp -d "$state_base/openshell-${1:?state label}.XXXXXXXX")

sandbox() { python3 "$repo/scripts/sandbox.py" "$@"; }
# Registered names, one per line, from the first column of status.
names() { sandbox status | awk '/^[^ ]+  (gateway=|workspace=retained)/ {print $1}'; }

sandbox_id() {
    [[ -f $DEV_SB_STATE/registry.json ]] &&
        jq -er --arg name "$1" '.names[$name] // empty' "$DEV_SB_STATE/registry.json"
}
state_dir() {
    local id
    id=$(sandbox_id "$1") && printf '%s/sandboxes/%s\n' "$DEV_SB_STATE" "$id"
}
registered() { local dir; dir=$(state_dir "$1") && [[ -f $dir/sandbox.json ]]; }

cleanup() {
    local result=$? cleanup_failed=0
    trap - EXIT
    python3 -B - "$repo/scripts" <<'PY' || cleanup_failed=1
import sys
sys.path.insert(0, sys.argv[1])
import sandbox
import state

root = state.state_root()
for box in state.registered(root):
    hidden = box.path / "sandbox.json.hidden"
    if hidden.exists():
        state.require_regular_state_path(box.path)
        if hidden.is_symlink() or box.manifest.exists() or box.manifest.is_symlink():
            sys.exit(f"Ambiguous manifest for {box.name}")
        hidden.rename(box.manifest)

# An interrupted first create may have no registered name to remove.
if state.read_registry(root).get("attempt"):
    sandbox.require_local_podman(start_machine=True)
    with state.reserve_host_services():
        sandbox.recover_attempt(root)

for box in state.registered(root):
    if box.side == "pending":
        sandbox.main(["upgrade", "revert", "--name", box.name])
for name in state.read_registry(root)["names"]:
    sandbox.main(["remove", name, "--delete-workspace"])

registry = state.read_registry(root)
if registry["names"] or registry.get("attempt") or any((root / "sandboxes").glob("*")):
    sys.exit("Unresolved sandbox state after cleanup")
PY
    if (( ! cleanup_failed )); then
        rm -r -- "$DEV_SB_STATE" || cleanup_failed=1
    fi
    if (( cleanup_failed )); then
        result=1
        printf 'Test state retained in %s\n' "$DEV_SB_STATE" >&2
    fi
    exit "$result"
}
trap cleanup EXIT

# Create without the checklist: create NAME [--options ID[,ID...]] [create flags...].
# Default-on options are dropped so results do not depend on local overlays.
create() {
    sandbox create "$1" --no-defaults "${@:2}"
}

pinned_ubuntu_base() {
    local base_image
    base_image=$(sed -n 's/^FROM \(docker\.io\/library\/ubuntu:[^ ]*@sha256:[0-9a-f]*\)$/\1/p' "$repo/images/dev/Dockerfile")
    if [[ -z $base_image || $base_image == *$'\n'* ]]; then
        printf 'Could not find one pinned Ubuntu base image in images/dev/Dockerfile\n' >&2
        return 1
    fi
    printf '%s\n' "$base_image"
}

# build_synthetic_image TAG [DOCKERFILE [CONTEXT]]
# Defaults to tests/lifecycle/synthetic/Dockerfile with tests/lifecycle/synthetic as context.
build_synthetic_image() {
    local tag=$1
    local dockerfile=${2:-"$repo/tests/lifecycle/synthetic/Dockerfile"}
    local context=${3:-"$repo/tests/lifecycle/synthetic"}
    local base_image
    base_image=$(pinned_ubuntu_base)
    podman build --quiet --tag "$tag" --build-arg BASE_IMAGE="$base_image" \
        --file "$dockerfile" "$context" >/dev/null
}

remove() { if registered "$1"; then sandbox remove "$1" --delete-workspace; fi; }

terminal() {
    local command
    printf -v command '%q ' python3 "$repo/scripts/sandbox.py" "$@"
    # TERM=dumb selects the plain create prompt so tests can pipe keystrokes.
    TERM=dumb script --quiet --return --command "$command" /dev/null
}

manifest() { local dir; dir=$(state_dir "$1") && jq -er "$2" "$dir/sandbox.json"; }

gateway() {
    python3 -B -c '
import sys
sys.path.insert(0, sys.argv[1])
import state
box = state.select_sandbox(state.state_root(), sys.argv[2])
sys.exit(box.cli(*sys.argv[3:], check=False).returncode)
' "$repo/scripts" "$@"
}

remote() {
    local name=$1 config
    shift
    config="$(state_dir "$name")/ssh_config"
    if [[ ! -f $config ]]; then
        config="$DEV_SB_STATE/$name.ssh"
        sandbox ssh-config "$name" > "$config"
    fi
    ssh -T -F "$config" -- "$(awk '/^Host / {print $2}' "$config")" "$@"
}

workload() {
    local name=$1
    shift
    gateway "$name" sandbox exec -n "$(sandbox_id "$name")" --timeout 180 --no-tty --no-login-shell -- "$@"
}

workload_sh() {
    local name=$1
    shift
    workload "$name" /bin/sh -eu -s -- "$@"
}

expect_failure() {
    local message=$1 output
    shift
    if output=$("$@" 2>&1); then
        printf 'Expected command to fail: %s\n' "$*" >&2
        return 1
    fi
    printf '%s\n' "$output"
    [[ $output == *"$message"* ]]
}

# Retry COMMAND... up to TRIES times, half a second apart.
retry() {
    local tries=$1 attempt
    shift
    for (( attempt = 1; attempt <= tries; attempt++ )); do
        "$@" >/dev/null 2>&1 && return 0
        sleep 0.5
    done
    return 1
}

# Any HTTP answer (even an error status) from URL means a server is listening.
http_answers() {
    python3 - "$1" <<'PY'
import sys
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None

try:
    with build_opener(ProxyHandler({}), NoRedirect()).open(sys.argv[1], timeout=2):
        pass
except HTTPError as response:
    response.close()
except (OSError, HTTPException, ValueError):
    sys.exit(1)
PY
}

# check_forward NAME REMOTE_PORT: wait for a server started on loopback REMOTE_PORT in the
# sandbox, find its managed forward in `sandbox status`, and reach it from the host.
check_forward() {
    local name=$1 port=$2 status forward local_port
    # shellcheck disable=SC2016 # Expanded by the sandbox shell.
    if ! retry 60 workload "$name" /bin/sh -c '[ "$(curl -s -o /dev/null -w "%{http_code}" --noproxy "*" \
            --max-time 2 "http://127.0.0.1:$1/")" != 000 ]' sh "$port"; then
        printf 'Timed out waiting for a server at 127.0.0.1:%s in %s\n' "$port" "$name" >&2
        return 1
    fi
    status=$(sandbox status "$name")
    printf '%s\n' "$status"
    forward=$(grep -oE "http://127\.0\.0\.1:[0-9]+->$port([^0-9]|$)" <<< "$status" | sed -n '1s/[^0-9]*$//p') || true
    if [[ -z $forward ]]; then
        printf 'Expected sandbox status to report a managed forward for port %s\n' "$port" >&2
        return 1
    fi
    if [[ $podman_remote != true && -r /proc/net/tcp ]]; then
        local_port=${forward#http://127.0.0.1:}
        python3 -B - "${local_port%%->*}" <<'PY' || return 1
import sys

port = int(sys.argv[1])
listeners = set()
for path in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        table = open(path)
    except FileNotFoundError:
        if path.endswith("6"):
            continue
        raise
    with table:
        next(table)
        for line in table:
            fields = line.split()
            address, number = fields[1].split(":")
            if fields[3] == "0A" and int(number, 16) == port:
                listeners.add(address)
if listeners != {"0100007F"}:
    sys.exit(f"Expected only 127.0.0.1 on port {port}, found {listeners}")
PY
    fi
    if ! retry 20 http_answers "${forward%->"$port"}/"; then
        printf 'Timed out reaching the forwarded server from the host at %s/\n' "${forward%->"$port"}" >&2
        return 1
    fi
}
