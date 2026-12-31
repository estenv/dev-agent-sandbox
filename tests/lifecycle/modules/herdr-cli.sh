# shellcheck shell=bash
smoke_test() {
    check_ssh_config "$name"
    workload "$name" /bin/sh -eu -c '
        python3 -c "import os, pty; m, s = pty.openpty(); os.close(m); os.close(s)"
        test "$(command -v herdr)" = "$HOME/.local/bin/herdr"
        test -O "$HOME/.local/bin/herdr"
        test -w "$HOME/.local/bin"
        config="${XDG_CONFIG_HOME:-$HOME/.config}/herdr/config.toml"
        grep -Fx "onboarding = false" "$config"
        grep -Fx "manage_ssh_config = false" "$config"
        herdr --version
        test ! -e /usr/local/bin/herdr
        # Stand in for `herdr update` replacing the user-owned copy.
        printf "#!/bin/sh\necho user-updated\n" > "$HOME/.local/bin/herdr.new"
        chmod 0755 "$HOME/.local/bin/herdr.new"
        mv "$HOME/.local/bin/herdr.new" "$HOME/.local/bin/herdr"
    '
    # Re-running the installer (as on an upgrade or after a restore) keeps the updated copy.
    workload "$name" /bin/sh -eu -c "$(installer_command herdr-cli)" |
        grep -Fx user-updated
}
