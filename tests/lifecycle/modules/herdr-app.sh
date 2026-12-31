# shellcheck shell=bash
smoke_test() {
    local version
    version=$(sed -n 's|.*releases.herdr.dev/core/\([0-9.]*\)/.*|\1|p' "$module_dir/herdr-app/Dockerfile" | head -n 1)
    check_ssh_config "$name"
    # Start below the pin so hc update must replace the binary.
    workload_sh "$name" "$version" 0.1.22 "$(installer_command herdr-app)" <<'SH'
        python3 -c "import os, pty; m, s = pty.openpty(); os.close(m); os.close(s)"
        test "$(command -v hc)" = "$HOME/.local/bin/hc"
        test "$(readlink "$HOME/.local/bin/hc")" = herdr-core
        test -O "$HOME/.local/bin/herdr-core"
        test ! -e /usr/local/bin/herdr-core
        hc --version | grep -Fx "hc $1"
        # `hc update` replaces an older user-owned core with the latest release.
        case $(uname -m) in
            x86_64|aarch64) arch=$(uname -m) ;;
            *) printf 'Unsupported architecture: %s\n' "$(uname -m)" >&2; exit 1 ;;
        esac
        latest=$(curl -fsS https://releases.herdr.dev/core/latest.json | jq -er .version)
        tmp=$(mktemp -d)
        curl -fsS -o "$tmp/core.tar.gz" "https://releases.herdr.dev/core/$2/herdr-core-linux-$arch.tar.gz"
        tar -xzf "$tmp/core.tar.gz" -C "$tmp" herdr-core
        install -m 0755 "$tmp/herdr-core" "$HOME/.local/bin/herdr-core"
        rm -rf "$tmp"
        hc --version | grep -Fx "hc $2"
        hc update
        hc --version | grep -Fx "hc $latest"
        test -O "$HOME/.local/bin/herdr-core"
        # Reinstalling must keep the updated copy.
        output=$(/bin/sh -eu -c "$3")
        printf '%s\n' "$output" | grep -Fx "hc $latest"
SH
}
