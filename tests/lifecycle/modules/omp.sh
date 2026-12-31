# shellcheck shell=bash
smoke_test() {
    workload "$name" /bin/sh -eu -c '
        test "$PI_AUTO_QA" = 0
        test "$OTEL_SDK_DISABLED" = true
        bun --version
        omp --version
        config="$HOME/.omp/agent/config.yml"
        grep -Fx "  otlpExportEnabled: false" "$config"
        grep -Fx "  autoqa: false" "$config"
        grep -Fx "  auto: false" "$config"
        grep -Fx "  autoUpdate: off" "$config"
        grep -Fx "  autoStart: off" "$config"
        test "$(sed -n "/^enabledModels:/,/^[^ ]/p" "$config" | grep "^  - ")" = "  - github-copilot/*"
        test -w "$config"
        test "$(stat -c %a "$config")" = 600
    '
}
