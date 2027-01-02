# Runs as /sbin/init before NixOS. Gives an unconfirmed update one boot, then restores the previous system.
state=/var/lib/sandbox-host
if [[ -f $state/previous ]]; then
    if [[ -f $state/tried ]]; then
        readlink -f /nix/var/nix/profiles/system > "$state/failed"
        ln -sfn "$(< "$state/previous")" /nix/var/nix/profiles/system
        rm -f "$state/previous" "$state/tried"
        echo 'sandbox-host: restored the previous system' > /dev/kmsg || true
    else
        touch "$state/tried"
    fi
    sync
fi
