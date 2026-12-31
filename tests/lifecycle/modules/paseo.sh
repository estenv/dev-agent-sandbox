# shellcheck shell=bash
smoke_test() {
    workload "$name" /bin/sh -eu -c '
        test "$PASEO_LISTEN" = 127.0.0.1:6767
        paseo --version
        test -w "$HOME/.local/bin/paseo"
        config=$HOME/.paseo/config.json
        test -w "$config"
        jq -e "
            .daemon.usage.enabled == false and .daemon.relay.enabled == false and
            .features.voiceMode.enabled == false and .features.dictation.enabled == false and
            .features.webUi.enabled == true
        " "$config"
    '
    local port
    port=$(serve_port paseo)
    sandbox serve --name "$name" paseo
    sandbox serve --name "$name" paseo 2>&1 | grep -F 'paseo is already running'
    sandbox serve --name "$name" paseo --logs >/dev/null
    check_forward "$name" "$port"
    workload "$name" curl --noproxy '*' -fsS "http://127.0.0.1:$port/" | grep '<title>Paseo</title>'
    workload "$name" paseo daemon status
    sandbox serve --name "$name" paseo --stop
}
