#!/usr/bin/env bash
# Run optional customization-module live smoke tests on a disposable Linux Podman host.
# Usage: tests/lifecycle/run-modules.sh [MODULE|SCRIPT.sh...]
# A SCRIPT.sh path runs an overlay's own smoke test, only when named. It can set
# options=ID[,ID...] to install several modules in its one sandbox, mod-SCRIPT (at most 19 characters).
set -euo pipefail
tests_dir="$(dirname -- "${BASH_SOURCE[0]}")/modules"
modules=("$@")
if (( $# == 0 )); then
    for file in "$tests_dir"/*.sh; do
        module=${file##*/}
        modules+=("${module%.sh}")
    done
fi
scripts=()
module_pattern='^[a-z0-9-]+$|^(.*/)?[a-z0-9-]+\.sh$'
for module in "${modules[@]}"; do
    script=$module
    [[ $module == *.sh ]] || script=$tests_dir/$module.sh
    if [[ ! $module =~ $module_pattern || ! -f $script ]]; then
        printf 'Unknown module: %s\n' "$module" >&2
        exit 2
    fi
    # Without a directory, the shell would look for the script on PATH.
    [[ $script == */* ]] || script=./$script
    already=0
    for existing in ${scripts[@]+"${scripts[@]}"}; do
        if [[ $existing == "$script" ]]; then
            already=1
            break
        fi
    done
    (( already )) || scripts+=("$script")
done

# shellcheck source=tests/lifecycle/lib.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" modules

module_dir="$repo/scripts/creation_options"
# Exercise the installer shipped by this checkout against a user-updated tool.
installer_command() {
    python3 -B -c '
import sys
sys.path.insert(0, sys.argv[1])
import creation_options
plan = creation_options.make_plan(creation_options.discover(), [sys.argv[2]])
print(plan["options"][-1]["install"]["command"])
' "$repo/scripts" "$1"
}

# Module pins, read once from the module source.
pin() { sed -n "s/^$2=//p" "$module_dir/$1/install"; }
serve_port() { jq -r .serve.port "$module_dir/$1/option.json"; }

check_ssh_config() {
    local name=$1 config_path
    config_path="$(state_dir "$name")/ssh_config"
    [[ -f "$config_path" ]]
    [[ $(stat -c '%a' "$config_path") == 600 ]]
    grep -Eq '_ssh-host-key SHA256:[A-Za-z0-9+/]{43}' "$config_path"
}

# Start PROGRAM with `sandbox serve`, check idempotency, the forward, readiness output, and --stop.
check_serve() {
    local name=$1 program=$2 port=$3 ready_pattern=${4:-'://[^[:space:]]*pair'} first output
    output=$(sandbox serve --name "$name")
    grep -Eq "^$program  port=$port  stopped$" <<< "$output" || {
        printf 'Expected %s stopped before startup, got %s\n' "$program" "$output" >&2
        return 1
    }
    # Server output may contain pairing tokens, including bare tokens outside URLs.
    first=$(sandbox serve --name "$name" "$program" 2>&1) || {
        printf '%s startup failed (exit %s).\n' "$program" "$?" >&2
        return 1
    }
    if [[ ! $first =~ $ready_pattern ]]; then
        printf '%s startup did not match %s.\n' "$program" "$ready_pattern" >&2
        if [[ $first =~ [Ll]istening[[:space:]]on ]]; then echo 'Listening address was printed.' >&2; fi
        return 1
    fi
    output=$(sandbox serve --name "$name" "$program" 2>&1) || {
        printf '%s repeated startup failed (exit %s).\n' "$program" "$?" >&2
        return 1
    }
    [[ $output == *"$program is already running"* ]] || {
        echo "$program did not report an already running server." >&2
        return 1
    }
    check_forward "$name" "$port"
    [[ $output =~ $ready_pattern ]] || {
        echo "$program omitted readiness output on repeated startup." >&2
        return 1
    }
    sandbox serve --name "$name" "$program" --stop
    output=$(sandbox serve --name "$name")
    grep -Eq "^$program  port=$port  stopped$" <<< "$output" || {
        printf 'Expected %s stopped after shutdown, got %s\n' "$program" "$output" >&2
        return 1
    }
}

# Report every failing module in one run: a rerun repeats the image build.
failed=
for script in "${scripts[@]}"; do
    module=${script##*/}
    module=${module%.sh}
    name=mod-$module
    printf '=== Module smoke test: %s ===\n' "$module"
    # Bash ignores -e in a tested command, so read the subshell's status separately.
    set +e
    (
        set -e
        options=$module
        # shellcheck disable=SC1090
        . "$script"
        create "$name" --options "$options"
        smoke_test
    )
    status=$?
    set -e
    remove "$name"
    if (( status )); then
        failed+=" $module"
        printf '=== FAIL: %s (exit %s) ===\n' "$module" "$status"
    else
        printf '=== PASS: %s ===\n' "$module"
    fi
done

if [[ -n $failed ]]; then
    printf 'Failed module smoke tests:%s\n' "$failed" >&2
    exit 1
fi
printf 'All requested module smoke tests passed.\n'
