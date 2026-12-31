# shellcheck shell=bash
smoke_test() {
    local latest pinned
    pinned=$(pin orca pinned_version)
    workload "$name" /bin/sh -eu -c '
        test "$(readlink -f "$HOME/.local/bin/orca-ide")" = "$HOME/.local/lib/orca-server/$1/bin/orca-ide"
        grep -qx "orca $1" "$HOME/.local/lib/orca-server/$1/VERSION"
        orca-ide --version
    ' sh "$pinned"
    check_serve "$name" orca "$(serve_port orca)"
    # Update: install the latest release (checked against its sums file), then restart the server.
    workload "$name" /sandbox/.local/bin/orca-server-update latest
    latest=$(workload "$name" /bin/sh -eu -c 'readlink -f "$HOME/.local/bin/orca-ide"')
    latest=${latest%/bin/orca-ide}
    latest=${latest##*/}
    [[ $latest =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ]]
    workload "$name" grep -qx "orca $latest" "/sandbox/.local/lib/orca-server/$latest/VERSION"
    workload "$name" orca-ide --version
    # Re-running the default installer (upgrade or restore) refreshes the updater and keeps the update.
    workload "$name" /bin/sh -eu -c "$(installer_command orca)"
    workload "$name" /bin/sh -eu -c "test \"\$(readlink -f \"\$HOME/.local/bin/orca-ide\")\" = \"\$HOME/.local/lib/orca-server/$latest/bin/orca-ide\""
    check_serve "$name" orca "$(serve_port orca)"
}
