# shellcheck shell=bash
smoke_test() {
    workload_sh "$name" <<'SH'
        fail() { echo "prime-agent check failed: $*" >&2; exit 1; }
        prime-agent --version || fail "prime-agent --version"
        test -x "$HOME/.local/share/prime-agent/prime-agent" || fail "binary not executable"
        uv_path=$(command -v uv) || fail "uv not on PATH"
        test "$uv_path" = "$HOME/.local/bin/uv" || fail "uv resolves to $uv_path, not ~/.local/bin/uv"
        test -f "${XDG_CONFIG_HOME:-$HOME/.config}/uv/uv-receipt.json" || fail "uv installer receipt missing"
        base=https://pub-728493de92a943e2a9b2d17b4719f318.r2.dev
        curl -fsS --max-time 15 -o /dev/null "$base/latest.json" || fail "vendor latest.json not reachable"
        catalog=https://raw.githubusercontent.com/PrimeIntellect-ai/prime-agent-catalog/main
        denied() {
            response=$("$1" -sS --max-time 15 "$catalog/$2" 2>&1) || true
            printf '%s\n' "$response" | jq -e '.error == "policy_denied"' >/dev/null ||
                fail "Expected policy denial for $1 requesting $2, got: $response"
        }
        denied /usr/bin/curl models/catalog.v1.json
        denied /usr/bin/curl plugins/catalog.v2.json

        test -w "$HOME/.prime/agent/settings.json"
        jq -e '
            .telemetry.enabled == false and .agentTraces.enabled == false and
            .allowedModels == ["github-copilot/*"] and .defaultProvider == "github-copilot" and
            .onboardingShown == true
        ' "$HOME/.prime/agent/settings.json"
SH
}
