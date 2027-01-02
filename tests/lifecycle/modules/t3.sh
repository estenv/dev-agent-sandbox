# shellcheck shell=bash
smoke_test() {
    local version
    version=$(sed -n 's|.*/t3-\([0-9.]*\)\.tar\.gz$|\1|p' "$module_dir/t3/Dockerfile" | head -n 1)
    workload "$name" /bin/sh -eu -c '
        t3 --version
        test "$(readlink -f "$HOME/.local/bin/t3")" = "$HOME/.t3/runtime/versions/$1/t3"
        /bin/sh -eu -c "$2"
        test -w "$HOME/.t3/userdata/settings.json"
    ' sh "$version" "$(installer_command t3)"
    workload_sh "$name" <<'SH'
        test "$T3CODE_HOST" = 127.0.0.1
        test "$T3CODE_LAN" = false
        test "$T3CODE_TAILSCALE_SERVE" = false
        jq -e '
            .enableProviderUpdateChecks == false and .enableAgentBrowserAccess == false and
            .guestSharingEnabled == false and .linkedEnvironmentsEnabled == false and
            .workflowsEnabled == false and .agentFeedback.mode == "off" and
            .backgroundActivity.overrides.automaticGitFetchInterval == 0 and
            .backgroundActivity.overrides.providerHealthRefreshInterval == 0
        ' "$HOME/.t3/userdata/settings.json"
SH
    check_serve "$name" t3 "$(serve_port t3)"
    # Not grep -q: it exits at the first match, and the log command then fails on the closed pipe.
    sandbox serve --name "$name" t3 --logs | grep 'T3CODE_OTEL_SDK_DISABLED is set' > /dev/null
}
