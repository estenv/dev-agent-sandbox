# shellcheck shell=bash
smoke_test() {
    local status=0
    workload "$name" pi --version
    workload_sh "$name" <<'SH'
        jq -e '
            .enableAnalytics == false and .defaultProvider == "github-copilot" and
            .enabledModels == ["github-copilot/*"]
        ' "$HOME/.pi/agent/settings.json"
SH
    # Only Node may connect to pi.dev, so curl is refused at the connection, before any HTTP response.
    workload "$name" curl -sS --max-time 15 https://pi.dev/api/latest-version || status=$?
    [[ $status == 7 ]]
    curl_denied() {
        gateway "$name" logs -n 500 --source sandbox -- "$(sandbox_id "$name")" |
            grep -E 'DENIED /usr/bin/curl\([0-9]+\) -> pi\.dev:443( |$)'
    }
    retry 30 curl_denied
    workload "$name" node --input-type=module -e '
        for (const path of ["/api/latest-version", "/api/models/providers/github-copilot"]) {
            const res = await fetch(`https://pi.dev${path}`, { signal: AbortSignal.timeout(15000) });
            if (!res.ok) throw Error(`Allowed route ${path} returned HTTP ${res.status}`);
        }
        for (const [method, path] of [
            ["GET", "/"],
            ["POST", "/api/latest-version"],
            ["GET", "/api/models/providers/openai"],
            ["POST", "/api/models/providers/github-copilot"],
        ]) {
            const res = await fetch(`https://pi.dev${path}`, { method, signal: AbortSignal.timeout(15000) });
            if (res.status !== 403 || (await res.json()).error !== "policy_denied")
                throw Error(`No policy denial for ${method} ${path}`);
        }
    '
}
