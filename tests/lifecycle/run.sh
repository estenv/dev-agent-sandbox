#!/usr/bin/env bash
# Run on a disposable Linux Podman host with the README prerequisites and util-linux script.
# shellcheck source=tests/lifecycle/lib.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" lifecycle

service_id() {
    podman ps -aq --filter "label=openshell-dev-sb.project=openshell-dev-sb-$(sandbox_id "$1")" \
        --filter "label=openshell-dev-sb.service=$2"
}

unset DEV_SB_LAUNCHER
[[ -z $(names) ]]
expect_failure "scripts/sandbox.py create" sandbox start
expect_failure "interactive terminal" sandbox create cancelled </dev/null

create lifecycle-a
[[ $(names) == lifecycle-a ]]
workload lifecycle-a node --input-type=module -e '
    const advisory = await fetch("https://registry.npmjs.org/-/npm/v1/security/advisories/bulk", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: "{}",
        signal: AbortSignal.timeout(10000),
    });
    if (!advisory.ok) throw Error(`npm bulk advisory returned HTTP ${advisory.status}`);
    try {
        await fetch("https://example.com/", { signal: AbortSignal.timeout(10000) });
        throw Error("Unlisted egress succeeded");
    } catch (error) {
        if (error.cause?.code !== "EACCES") throw error;
    }
'
workload lifecycle-a git ls-remote --heads https://github.com/octocat/Hello-World.git >/dev/null
expect_failure 'already registered' sandbox create lifecycle-a --no-defaults
sandbox status | grep -Ex 'lifecycle-a  gateway=running  workload=running  ssh=openshell-lifecycle-a-[0-9a-f]{10}  keyring=enabled'
sandbox status --details | grep -F 'State: running'
manifest_a="$(state_dir lifecycle-a)/sandbox.json"
manifest_before=$(sha256sum "$manifest_a")
gateway_a=$(service_id lifecycle-a gateway)
gateway_started=$(podman inspect --format '{{.State.StartedAt}}' "$gateway_a")
sandbox remove lifecycle-a --dry-run | grep -F 'Workspace volume to retain: openshell-sandbox-'
[[ $(sha256sum "$manifest_a") == "$manifest_before" ]]
[[ $(podman inspect --format '{{.State.Running}} {{.State.StartedAt}}' "$gateway_a") == "true $gateway_started" ]]
tar -C "$repo/tests" -czf "$DEV_SB_STATE/toolchain-fixtures.tar.gz" development
sandbox upload --name lifecycle-a "$DEV_SB_STATE/toolchain-fixtures.tar.gz" /sandbox/toolchain-fixtures.tar.gz
workload lifecycle-a /bin/sh -eu -c '
    test_dir=$(mktemp -d /sandbox/toolchain-fixtures.XXXXXX)
    trap '"'"'rm -r -- "$test_dir" /sandbox/toolchain-fixtures.tar.gz'"'"' EXIT
    tar -xzf /sandbox/toolchain-fixtures.tar.gz -C "$test_dir"
    cd /sandbox
    /bin/sh "$test_dir/development/run.sh"
'
# The preinstalled uv is user-owned and self-updates through the baseline egress.
workload lifecycle-a /bin/sh -eu -c '
    test "$(command -v uv)" = /sandbox/.local/bin/uv
    test "$(stat -c %u /sandbox/.local/bin/uv)" = "$(id -u)"
    uv --version
    uv self update
    uv --version
'
# /dev/shm takes POSIX semaphores, while Landlock still denies world-writable paths outside the policy.
workload lifecycle-a /bin/sh -eu -c '
    python3 -c "import multiprocessing; multiprocessing.Lock()"
    if touch /run/lock/landlock-probe 2>/dev/null; then echo "Landlock allowed a write to /run/lock" >&2; exit 1; fi
'

echo 'persistent-a' > "$DEV_SB_STATE/fixture.txt"
sandbox upload --name lifecycle-a "$DEV_SB_STATE/fixture.txt" /sandbox/lifecycle-marker
[[ $(workload lifecycle-a cat /sandbox/lifecycle-marker) == persistent-a ]]
mkdir -p "$DEV_SB_STATE/upload-dir/nested"
echo 'dir-upload' > "$DEV_SB_STATE/upload-dir/nested/file.txt"
sandbox upload --name lifecycle-a "$DEV_SB_STATE/upload-dir"
workload lifecycle-a /bin/sh -eu -c '
    test "$(cat /sandbox/upload-dir/nested/file.txt)" = dir-upload
    test "$(stat -c %u /sandbox/upload-dir/nested/file.txt)" = "$(id -u)"
'
printf 'printf "%%s\\n" SHELL_CONNECTED\nexit\n' | terminal shell |
    tr -d '\r' | grep -Fx 'SHELL_CONNECTED'
# Exercise the interactive checklist without installing defaults from local overlays.
printf '0\n1\ncancel\n' | terminal create lifecycle-b | tee "$DEV_SB_STATE/create.log"
grep -Fq "Enter an option number" "$DEV_SB_STATE/create.log"
[[ $(names) == lifecycle-a && $(sandbox use) == lifecycle-a ]]
options_dir="$repo/tests/lifecycle/upgrade-options"
# lifecycle-b and lifecycle-recovery exercise forwards, backup/restore and recovery
# without toolchains; use the synthetic image so their workspaces stay tiny.
light_image=localhost/openshell-dev-sb-light:test
build_synthetic_image "$light_image"
expect_failure fixture-install-failed sandbox create lifecycle-b --no-defaults \
    --image "$light_image" --option-dir "$options_dir" --options fail-install
[[ $(names) == lifecycle-a && $(sandbox use) == lifecycle-a ]]
[[ $(find "$DEV_SB_STATE/sandboxes" -name sandbox.json) == "$manifest_a" ]]
expect_failure 'No sandbox named' sandbox ssh-config lifecycle-b
[[ $(workload lifecycle-a cat /sandbox/lifecycle-marker) == persistent-a ]]
sandbox create lifecycle-b --no-defaults --image "$light_image" --option-dir "$options_dir" --options fixture-server
sandbox serve --name lifecycle-b fixture-server
workload lifecycle-b test ! -e /sandbox/failed-attempt
[[ $(names) == $'lifecycle-a\nlifecycle-b' ]]
# The newest sandbox becomes the default; without a default, ambiguous commands list the names.
[[ $(sandbox use) == lifecycle-b ]]
registry="$DEV_SB_STATE/registry.json"
jq '.default = null' "$registry" > "$registry.tmp"
mv "$registry.tmp" "$registry"
expect_failure 'lifecycle-a, lifecycle-b' sandbox start
expect_failure 'lifecycle-a, lifecycle-b' sandbox stop
sandbox use lifecycle-b >/dev/null
expect_failure 'No sandbox named' sandbox status missing
printf 'trusted-host-only\n' > "$DEV_SB_STATE/host-marker"
for name in lifecycle-a lifecycle-b; do
    workload "$name" /bin/sh -eu -c 'test ! -S /var/run/podman.sock; test ! -S /var/run/docker.sock; test ! -f "$1"' sh "$DEV_SB_STATE/host-marker"
    [[ $(gateway "$name" sandbox list --names) == "$(sandbox_id "$name")" ]]
done
raw_image_id=$(podman image inspect --format '{{.Id}}' "$(manifest lifecycle-a .image_ref)")
[[ "sha256:${raw_image_id#sha256:}" == "$(manifest lifecycle-a .image_id)" ]]

baseline=$(manifest lifecycle-a .creation_plan.policy)
sandbox policy lint --name lifecycle-a "$repo/policy/public-packages.json"
jq '.network_policies = {}' "$repo/policy/public-packages.json" > "$DEV_SB_STATE/deny-all.json"
sandbox policy set --name lifecycle-a "$DEV_SB_STATE/deny-all.json"
workload lifecycle-a node --input-type=module -e '
    try {
        await fetch("https://registry.npmjs.org/npm", { signal: AbortSignal.timeout(10000) });
        throw Error("npm registry reachable under deny-all policy");
    } catch (error) {
        if (error.cause?.code !== "EACCES") throw error;
    }
'
sandbox policy get --name lifecycle-a --base > "$DEV_SB_STATE/policy-before"

ca_sha_before=$(sha256sum "$(state_dir lifecycle-a)/tls/ca.crt")
gateway_b=$(service_id lifecycle-b gateway)
sandbox stop lifecycle-a
sandbox stop lifecycle-a
[[ $(names) == $'lifecycle-a\nlifecycle-b' ]]
sandbox status | grep -Ex 'lifecycle-a  gateway=stopped  workload=stopped  ssh=openshell-lifecycle-a-[0-9a-f]{10}  keyring=stopped'
gateway_started=$(podman inspect --format '{{.State.StartedAt}}' "$gateway_a")
sandbox status --details | grep -F 'The stopped gateway still belongs to this sandbox.'
sandbox remove lifecycle-a --dry-run --delete-workspace | grep -F 'Workspace volume to remove: openshell-sandbox-'
[[ $(podman inspect --format '{{.State.Running}} {{.State.StartedAt}}' "$gateway_a") == "false $gateway_started" ]]
[[ $(podman inspect --format '{{.State.Running}}' "$gateway_b") == true ]]
workload lifecycle-b true
sandbox backup --name lifecycle-a "$DEV_SB_STATE/workspace.tar.gz"
[[ $(tar -xOzf "$DEV_SB_STATE/workspace.tar.gz" ./lifecycle-marker) == persistent-a ]]
[[ ! -e "$DEV_SB_STATE/workspace.tar.gz.policy.json" ]]
sandbox start lifecycle-a
sandbox start lifecycle-a
[[ $(service_id lifecycle-a gateway) == "$gateway_a" ]]
[[ $(sha256sum "$(state_dir lifecycle-a)/tls/ca.crt") == "$ca_sha_before" ]]
[[ $(workload lifecycle-a cat /sandbox/lifecycle-marker) == persistent-a ]]
sandbox policy get --name lifecycle-a --base > "$DEV_SB_STATE/policy-after"
cmp "$DEV_SB_STATE/policy-before" "$DEV_SB_STATE/policy-after"
[[ $(manifest lifecycle-a .creation_plan.policy) == "$baseline" ]]

# Simulate gateway loss while its workload is active. Status should leave the gateway down.
podman stop "$gateway_a" >/dev/null
sandbox status lifecycle-a
[[ $(podman inspect --format '{{.State.Running}}' "$gateway_a") == false ]]
# OpenShell stops the workload with its gateway, without a recorded stop. Opening a shell recovers both.
printf 'cat /sandbox/lifecycle-marker\nexit\n' | terminal shell lifecycle-a |
    tr -d '\r' | grep -Fx 'persistent-a'
# Connecting with plain ssh starts a stopped sandbox; concurrent connections share one start.
ssh_alias=$(sandbox status lifecycle-a | sed -n 's/.*  ssh=\([^ ]*\).*/\1/p')
for connections in 1 2; do
    sandbox stop lifecycle-a
    pids=()
    for index in $(seq "$connections"); do
        ssh -F "$(state_dir lifecycle-a)/ssh_config" "$ssh_alias" cat /sandbox/lifecycle-marker \
            > "$DEV_SB_STATE/ssh-$index.out" &
        pids+=($!)
    done
    for pid in "${pids[@]}"; do wait "$pid"; done
    for index in $(seq "$connections"); do [[ $(cat "$DEV_SB_STATE/ssh-$index.out") == persistent-a ]]; done
    sandbox status lifecycle-a | grep -F 'workload=running'
done
# With autostart disabled, connecting leaves a stopped sandbox alone but still reaches a running one.
sandbox autostart disable --name lifecycle-a
[[ $(ssh -F "$(state_dir lifecycle-a)/ssh_config" "$ssh_alias" cat /sandbox/lifecycle-marker) == persistent-a ]]
sandbox stop lifecycle-a
expect_failure 'SSH autostart is disabled' ssh -F "$(state_dir lifecycle-a)/ssh_config" "$ssh_alias" true
sandbox status lifecycle-a | grep -F 'workload=stopped' | grep -F 'autostart=disabled'
sandbox autostart enable --name lifecycle-a
[[ $(ssh -F "$(state_dir lifecycle-a)/ssh_config" "$ssh_alias" cat /sandbox/lifecycle-marker) == persistent-a ]]
# Backing up a running sandbox stops it for the archive and starts it again.
sandbox backup --name lifecycle-b "$DEV_SB_STATE/running.tar.gz" | tee "$DEV_SB_STATE/backup-running.log"
grep -Fx 'Stopping lifecycle-b for backup.' "$DEV_SB_STATE/backup-running.log"
workload lifecycle-b true
# A server left running comes back whenever its sandbox starts.
serve_output=$(sandbox serve --name lifecycle-b)
grep -Eq '^fixture-server  port=8765  running' <<< "$serve_output"

# Simulate a host reboot: every container and host forward exits without a recorded stop.
for filter in "label=openshell-dev-sb.project=openshell-dev-sb-$(sandbox_id lifecycle-b)" \
        "label=openshell.ai/sandbox-id=$(manifest lifecycle-b .workload_id)"; do
    podman ps -q --filter "$filter" | while read -r container; do podman stop --time 0 "$container" >/dev/null; done
done
python3 -B - "$repo/scripts" <<'PY'
import json
import os
import signal
import sys

sys.path.insert(0, sys.argv[1])
import forwarding
import state

box = state.select_sandbox(state.state_root(), "lifecycle-b")
for entry in json.loads((box.path / "forwards.json").read_text()):
    if forwarding.forward_is_active(box, entry):
        try:
            os.kill(entry["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
PY
sandbox status lifecycle-b
[[ $(podman inspect --format '{{.State.Running}}' "$(service_id lifecycle-b gateway)") == false ]]
# The workspace can be backed up in this state, even with a gateway that cannot start.
gateway_config="$(state_dir lifecycle-b)/gateway.local.toml"
mv -- "$gateway_config" "$gateway_config.hidden"
sandbox backup --name lifecycle-b "$DEV_SB_STATE/unclean.tar.gz"
mv -- "$gateway_config.hidden" "$gateway_config"
gzip -t "$DEV_SB_STATE/unclean.tar.gz"
[[ $(podman inspect --format '{{.State.Running}}' "$(service_id lifecycle-b gateway)") == false ]] || {
    echo 'Gateway was running or missing after the offline backup.' >&2
    exit 1
}
# Opening a shell starts the sandbox, its forwards and its server again.
printf 'Checking shell recovery after offline backup.\n'
if ! printf 'printf "%%s\\n" SHELL_CONNECTED\nexit\n' | terminal shell lifecycle-b |
    tr -d '\r' > "$DEV_SB_STATE/reconnect.log"; then
    cat "$DEV_SB_STATE/reconnect.log" >&2
    sandbox status --details >&2 || true
    exit 1
fi
grep -aFx 'SHELL_CONNECTED' "$DEV_SB_STATE/reconnect.log" || {
    echo 'Shell exited without printing the expected marker.' >&2
    cat "$DEV_SB_STATE/reconnect.log" >&2
    exit 1
}
sandbox status lifecycle-b | grep -F 'workload=running'
serve_output=$(sandbox serve --name lifecycle-b)
grep -Eq '^fixture-server  port=8765  running' <<< "$serve_output"
server_url=$(sandbox forward --name lifecycle-b --list | sed -n 's/^\(http:[^ ]*\) -> lifecycle-b:8765 .*/\1/p')
retry 20 http_answers "$server_url"
sandbox serve --name lifecycle-b fixture-server --stop

archive="$DEV_SB_STATE/workspace.tar.gz"
digest=$(sha256sum "$archive")
ln -s "$DEV_SB_STATE/absent" "$DEV_SB_STATE/link.tar.gz"
for destination in "$archive" "$DEV_SB_STATE/link.tar.gz"; do
    expect_failure '' sandbox backup --name lifecycle-b "$destination"
done
[[ -L "$DEV_SB_STATE/link.tar.gz" && ! -e "$DEV_SB_STATE/absent" ]]
workload lifecycle-b true
expect_failure 'registered' sandbox restore --name lifecycle-b "$archive" --no-defaults
printf 'invalid archive' > "$DEV_SB_STATE/corrupt.tar.gz"
expect_failure '' sandbox restore --name lifecycle-recovery "$DEV_SB_STATE/corrupt.tar.gz" \
    --no-defaults --image "$light_image"
output=$(expect_failure fixture-install-failed sandbox restore --name lifecycle-recovery "$archive" \
    --no-defaults --image "$light_image" --option-dir "$options_dir" --options fail-install)
grep -F persistent-a <<< "$output"
[[ $(sandbox use) == lifecycle-b && $(names) == $'lifecycle-a\nlifecycle-b' ]]
[[ $(sha256sum "$archive") == "$digest" ]]
[[ $(workload lifecycle-a cat /sandbox/lifecycle-marker) == persistent-a ]]
sandbox restore --name lifecycle-recovery "$archive" --no-defaults \
    --image "$light_image" --option-dir "$options_dir" --options upgrade-grant
workload lifecycle-recovery test ! -e /sandbox/failed-attempt
[[ $(workload lifecycle-recovery cat /sandbox/lifecycle-marker) == persistent-a ]]
# The deny-all policy set directly on lifecycle-a is not carried over; the module policy stays.
sandbox policy get --name lifecycle-recovery --base | jq -e '.network_policies | has("upgrade_grant")' >/dev/null
sandbox stop lifecycle-recovery
recovery_id=$(sandbox_id lifecycle-recovery)
recovery_manifest="$DEV_SB_STATE/sandboxes/$recovery_id/sandbox.json"
mv -- "$recovery_manifest" "$recovery_manifest.hidden"
inventory=$(sandbox status --details)
mv -- "$recovery_manifest.hidden" "$recovery_manifest"
grep -F 'Managed resources without a verified registration' <<< "$inventory"
grep -F "$recovery_id — launcher state:" <<< "$inventory"
sandbox remove lifecycle-recovery
sandbox status --details | grep -F 'State: workspace retained'
sandbox remove lifecycle-recovery --delete-workspace --dry-run | grep -F 'Workspace volume to remove: openshell-sandbox-'
sandbox backup --name lifecycle-recovery "$DEV_SB_STATE/retained.tar.gz"
[[ $(tar -xOzf "$DEV_SB_STATE/retained.tar.gz" ./lifecycle-marker) == persistent-a ]]
workload lifecycle-b true
sandbox remove lifecycle-recovery --delete-workspace
expect_failure 'No sandbox named' sandbox status lifecycle-recovery
expect_failure 'No sandbox named' sandbox remove lifecycle-recovery --dry-run
workload lifecycle-b true

# Podman pruning deletes the containers of a stopped sandbox. Its workspace can still be saved and removed.
sandbox stop lifecycle-a
pruned_id=$(manifest lifecycle-a .workload_id)
podman ps -aq --filter "label=openshell.ai/sandbox-id=$pruned_id" | while read -r container; do podman rm -v "$container" >/dev/null; done
podman rm -v "$gateway_a" >/dev/null
sandbox status lifecycle-a | grep -F 'Gateway for lifecycle-a is missing.'
expect_failure 'backup --name lifecycle-a' sandbox start lifecycle-a
sandbox backup --name lifecycle-a "$DEV_SB_STATE/pruned.tar.gz"
[[ $(tar -xOzf "$DEV_SB_STATE/pruned.tar.gz" ./lifecycle-marker) == persistent-a ]]
sandbox remove lifecycle-a --delete-workspace
[[ -z $(podman volume ls -q --filter "label=openshell.ai/sandbox-id=$pruned_id") ]]
[[ -z $(podman secret ls --format '{{.Name}}' | grep -F "$pruned_id") ]]
[[ $(names) == lifecycle-b ]]
printf 'Named lifecycle checks passed.\n'
