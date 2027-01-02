# sandbox-host-update CLOSURE SYSTEM: install a prebuilt system in place, as root.
# Exit 3 means the new system was unhealthy and the previous one is running again.
closure=$1 system=$2
profile=/nix/var/nix/profiles/system
previous=$(readlink -f "$profile")

activate() {
    nix-env --profile "$profile" --set "$1"
    "$1/bin/switch-to-configuration" switch || echo "switch-to-configuration exited with $?" >&2
}
healthy() {
    runuser -u sandbox -- env XDG_RUNTIME_DIR="/run/user/$(id -u sandbox)" \
        PATH=/run/wrappers/bin:/run/current-system/sw/bin /run/current-system/sw/bin/sandbox-host-health
}

nix-store --import < "$closure" > /dev/null
activate "$system"
if healthy; then exit 0; fi
echo 'The update is unhealthy; restoring the previous system.' >&2
activate "$previous"
healthy && exit 3
exit 1
