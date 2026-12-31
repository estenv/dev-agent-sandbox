#!/usr/bin/env bash
# Light live policy test: a minimal synthetic workload, a real gateway and supervisor.
# Only the explicit inconclusive exit below may return 2, including during setup.
set -E
trap 'if [[ $? == 2 ]]; then exit 1; fi' ERR
# shellcheck source=tests/lifecycle/lib.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" light

name=light
fixtures="$repo/tests/lifecycle/synthetic"
test_image=localhost/openshell-dev-sb-light:test
options_dir="$repo/tests/lifecycle/upgrade-options"
inconclusive=0
now() { python3 -c 'import time; print(f"{time.time():.3f}")'; }
elapsed() { python3 -c 'import sys; print(f"{float(sys.argv[2]) - float(sys.argv[1]):.1f}s")' "$@"; }

base_image=$(sed -n 's/^FROM \(docker\.io\/library\/ubuntu:[^ ]*@sha256:[0-9a-f]*\)$/\1/p' "$repo/images/dev/Dockerfile")
if [[ -z $base_image || $base_image == *$'\n'* ]]; then
    printf 'Could not find one pinned Ubuntu base image in images/dev/Dockerfile\n' >&2
    exit 1
fi
t0=$(now)
podman build --quiet --tag "$test_image" --build-arg BASE_IMAGE="$base_image" "$fixtures" >/dev/null
t1=$(now)
create "$name" --image "$test_image"
t2=$(now)

printf 'trusted-host-only\n' > "$DEV_SB_STATE/host-marker"
workload "$name" /bin/sh -eu -c '[ "$(id -u)" = 10001 ]; touch /sandbox/light-write; rm /sandbox/light-write
    test ! -S /var/run/podman.sock; test ! -S /run/podman/podman.sock; test ! -S /var/run/docker.sock
    test ! -e "$1"' sh "$DEV_SB_STATE/host-marker"

probe() {
    local rc=0
    python3 -B "$repo/tests/lifecycle/light_probes.py" "$name" "$1" || rc=$?
    if (( rc == 2 )); then
        inconclusive=1
    else
        return "$rc"
    fi
}

probe baseline
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options upgrade-grant --dry-run >/dev/null
probe dry-run
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options upgrade-grant >/dev/null
probe grant
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults >/dev/null
probe removed

t3=$(now)

printf 'Times: image build %s, sandbox create %s, isolation and probes %s\n' \
    "$(elapsed "$t0" "$t1")" "$(elapsed "$t1" "$t2")" "$(elapsed "$t2" "$t3")"
if (( inconclusive )); then
    printf 'Some probes were unreachable or ambiguous\n' >&2
    exit 2
fi
printf 'Light checks passed.\n'
