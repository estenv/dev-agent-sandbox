# shellcheck shell=bash
smoke_test() {
    workload_sh "$name" <<'SH'
        test "$OPENCODE_DISABLE_FREE_MODELS" = 1
        jq -e '
            .websearch == false and .share == "disabled" and .update == "notify" and
            ([.policies[] | select(.action == "provider.use") | [.resource, .effect]] ==
                [["*", "deny"], ["github-copilot", "allow"]])
        ' "${XDG_CONFIG_HOME:-$HOME/.config}/opencode/opencode.json"
        test "$(command -v opencode)" = "$HOME/.local/bin/opencode"
        test -w "$HOME/.local/bin/opencode"
        opencode --version
SH
    check_serve "$name" opencode "$(serve_port opencode)" 'listening on'
}
