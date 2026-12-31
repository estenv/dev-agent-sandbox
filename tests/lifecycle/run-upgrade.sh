#!/usr/bin/env bash
# Live upgrade test; requires the normal launcher prerequisites.
# shellcheck source=tests/lifecycle/lib.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" upgrade

name=upgrade-a
config=/sandbox/.config/upgrade-test/settings.json
value=synthetic-upgrade-keyring-value
options_dir="$repo/tests/lifecycle/upgrade-options"

live_policy() { sandbox policy get --name "$name" --base; }
check_workspace() {
    [[ $(workload "$name" fixture-cli) == user-updated ]]
    [[ $(workload "$name" cat /sandbox/upgrade-marker) == kept ]]
    workload "$name" test ! -e /sandbox/failed-attempt
    [[ $(workload "$name" cat /sandbox/.local/bin/uv) == "$updated_uv" ]]
    [[ $(workload "$name" uv --version) == user-updated-uv ]]
    [[ $(sandbox ssh-config "$name" | awk '/^Host / {print $2}') == "$alias_before" ]]
    [[ $(workload "$name" cat "$config") == '{"user": true}' ]]
    [[ $(remote "$name" secret-tool lookup key openshell-upgrade) == "$value" ]]
}

create "$name" --option-dir "$options_dir" --options fixture-cli
[[ $(workload "$name" fixture-cli) == installed ]]
workload "$name" /bin/sh -eu -c 'printf "#!/bin/sh\necho user-updated\n" > "$HOME/.local/bin/fixture-cli"'
old_id=$(sandbox_id "$name")
alias_before=$(sandbox ssh-config "$name" | awk '/^Host / {print $2}')
updated_uv='#!/bin/sh
echo user-updated-uv'
workload_sh "$name" "$updated_uv" <<'SH'
    cd "$HOME/.local/bin"
    mv uv uv.original
    printf '%s\n' "$1" > uv
    chmod 755 uv
SH
workload "$name" /bin/sh -eu -c "printf kept > /sandbox/upgrade-marker
    mkdir -p ${config%/*} && printf '{\"user\": true}' > $config"
printf %s "$value" | remote "$name" secret-tool store --label=Upgrade key openshell-upgrade

create upgrade-peer
workload upgrade-peer touch /sandbox/peer-marker
for state in running stopped; do
    if [[ $state == stopped ]]; then sandbox stop "$name"; fi
    output=$(expect_failure fixture-install-failed sandbox upgrade --name "$name" --no-defaults --no-rebuild \
        --option-dir "$options_dir" --options fail-install)
    grep -F kept <<< "$output"
    [[ $(sandbox_id "$name") == "$old_id" && $(sandbox use) == upgrade-peer ]]
    [[ $(names) == $'upgrade-a\nupgrade-peer' ]]
    sandbox status "$name" | grep -F "workload=$state"
    if [[ $state == stopped ]]; then sandbox start "$name"; fi
    check_workspace
    workload upgrade-peer test -f /sandbox/peer-marker
done
sandbox use "$name"
remove upgrade-peer

# A grant applied directly on the gateway blocks a scripted upgrade until it is discarded.
live_policy | jq '.network_policies.direct_grant = {
    endpoints: [{host: "example.org", port: 443, protocol: "rest", enforcement: "enforce", access: "read-only"}],
    binaries: [{path: "/usr/bin/curl"}]}' > "$DEV_SB_STATE/direct.json"
sandbox policy set --name "$name" "$DEV_SB_STATE/direct.json" | grep -F 'upgrade policy'
output=$(expect_failure '--discard-policy-changes' sandbox upgrade --name "$name" --no-defaults --option-dir "$options_dir" --options upgrade-tool)
grep -F 'rule direct_grant: example.org:443' <<< "$output"
grep -F '"id": "local-policy"' <<< "$output"
[[ $(names) == "$name" ]]

sandbox upgrade --name "$name" --no-defaults --no-rebuild --option-dir "$options_dir" --options upgrade-tool --discard-policy-changes
new_id=$(sandbox_id "$name")
[[ $new_id != "$old_id" && $(sandbox_id "$name-previous") == "$old_id" ]]
[[ $(names) == "$name"$'\n'"$name-previous" ]]
sandbox status "$name-previous" | grep -F 'workload=stopped' | grep -F 'upgrade=previous'
sandbox status "$name" | grep -F 'workload=running' | grep -F 'upgrade=pending'
[[ $(sandbox use) == "$name" ]]
workload "$name" test -f /sandbox/upgrade-tool
check_workspace
live_policy | jq -e '.network_policies | has("direct_grant") | not' >/dev/null
expect_failure 'pending upgrade' sandbox remove "$name"
expect_failure 'pending upgrade' sandbox upgrade --name "$name-previous"

# Revert restores the original under its name and deletes the upgraded sandbox.
sandbox upgrade revert --name "$name" --dry-run
[[ $(sandbox_id "$name") == "$new_id" && $(sandbox_id "$name-previous") == "$old_id" ]]
sandbox upgrade revert --name "$name"
[[ $(names) == "$name" && $(sandbox_id "$name") == "$old_id" ]]
[[ ! -e "$DEV_SB_STATE/sandboxes/$new_id" ]]
check_workspace
live_policy | jq -e '.network_policies | has("direct_grant")' >/dev/null

# Without option flags, a scripted upgrade keeps the current selection.
sandbox upgrade --name "$name" --no-rebuild --option-dir "$options_dir" --discard-policy-changes </dev/null
manifest "$name" '.creation_plan.selected == ["fixture-cli"]' >/dev/null
check_workspace
sandbox upgrade finalize --name "$name" --dry-run | grep -F 'Workspace volume to remove'
sandbox upgrade finalize --name "$name"
[[ $(names) == "$name" ]]
[[ ! -e "$DEV_SB_STATE/sandboxes/$old_id" ]]

# A policy-only module is applied in place; adding one that installs needs a full upgrade.
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options fixture-cli,upgrade-grant --dry-run |
    grep -F '+ rule upgrade_grant: example.com:443'
live_policy | jq -e '.network_policies | has("upgrade_grant") | not' >/dev/null
# Applying it starts a stopped sandbox.
sandbox stop "$name"
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options fixture-cli,upgrade-grant |
    grep -F "Restart $name to apply the filesystem changes"
live_policy | jq -e '.network_policies | has("upgrade_grant")' >/dev/null
manifest "$name" '.creation_plan.selected == ["fixture-cli", "upgrade-grant"]' >/dev/null
sandbox forward --name "$name" --list | grep -F -- "-> $name:18627 "
live_policy | jq -e '.filesystem_policy.read_only | index("/srv") != null' >/dev/null
# Filesystem changes in either direction wait for the restart the launcher asks for.
expect_failure "Permission denied" workload "$name" env LC_ALL=C ls -A /srv
sandbox stop "$name"
sandbox start "$name"
workload "$name" ls -A /srv >/dev/null
expect_failure 'upgrade to change upgrade-tool' \
    sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options fixture-cli,upgrade-grant,upgrade-tool
expect_failure 'upgrade to change fixture-cli' \
    sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options upgrade-grant
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options fixture-cli |
    grep -F "Restart $name to apply the filesystem changes"
sandbox forward --name "$name" --list | grep -F 'No active port forwards'
live_policy | jq -e '(.network_policies | has("upgrade_grant") | not) and
    (.filesystem_policy.read_only | index("/srv") == null)' >/dev/null
sandbox stop "$name"
sandbox start "$name"
expect_failure "Permission denied" workload "$name" env LC_ALL=C ls -A /srv
check_workspace

# A module's MCP server runs on the host, and only its allowed tools reach the sandbox.
mkdir -p "$DEV_SB_STATE/mcp-options/host-server"
jq -n --arg server "$repo/tests/lifecycle/mcp_server.py" '{id: "host-server", label: "Host server", help: "MCP fixture",
    host_mcp: {fixture: {command: ["python3", $server], tools: ["echo", "linger"]}}}' > "$DEV_SB_STATE/mcp-options/host-server/option.json"
mcp_ready() {
    local output
    output=$(sandbox status "$name") && grep -q 'host-mcp=ready' <<< "$output"
}
mcp_servers_gone() { ! pgrep -f "$repo/tests/lifecycle/mcp_server.py" >/dev/null; }
relay_gone() { ! pgrep -f "_mcp-relay $(sandbox_id "$name")" >/dev/null; }
mcp_tool() { workload "$name" python3 /sandbox/mcp_client.py fixture "$@"; }
sandbox upload --name "$name" "$repo/tests/lifecycle/mcp_client.py"
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --option-dir "$DEV_SB_STATE/mcp-options" --options host-server |
    grep -F '+ host MCP server fixture: python3'
retry 60 mcp_ready
pid=$(mcp_tool echo '{"text": "hello"}' | sed -n 's/ hello$//p')
[[ -n $pid ]]
[[ $(mcp_tool forbidden) == *'does not allow'* ]]
mcp_tool linger
retry 40 mcp_servers_gone
sandbox logs --mcp "$name" | grep 'refused.*forbidden'
mcp_tool echo --hold > "$DEV_SB_STATE/mcp-held" &
held=$!
retry 20 test -s "$DEV_SB_STATE/mcp-held"
sandbox stop "$name"
wait "$held" || true
retry 40 relay_gone
retry 40 mcp_servers_gone
sandbox start "$name"
retry 60 mcp_ready
mcp_tool echo
sandbox upgrade policy --name "$name" --option-dir "$options_dir" --no-defaults --options fixture-cli |
    grep -F -- '- host MCP server fixture'
retry 40 relay_gone
[[ $(sandbox status "$name") != *host-mcp* ]]
expect_failure 'not connected' workload "$name" /sandbox/.local/bin/sandbox-mcp fixture
printf 'Upgrade checks passed.\n'
