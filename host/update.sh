# sandbox-host-update check VERSION SYSTEM (as the sandbox user)
# sandbox-host-update install CLOSURE SYSTEM | confirm (as root)
# An installed system runs after the next restart, which confirms it once it is healthy. Otherwise the restart after that
# returns to the previous system (boot-guard.sh), even if the new one cannot boot.
state=/var/lib/sandbox-host
profile=/nix/var/nix/profiles/system
case $1 in
    check)
        # Prints what the launcher should do: current, failed (said once per system), skipped, busy, installed or ready.
        told=$HOME/.local/state/sandbox-host-failed
        if (( $(< /etc/sandbox-host-version) >= $2 )); then
            # Until this system is confirmed, another restart would count as a failure and return to the previous one.
            for (( second = 0; second < 30; second++ )); do
                [[ -f $state/previous && $(readlink -f "$profile") == "$(readlink -f /run/current-system)" ]] || break
                sleep 1
            done
            echo current
        elif [[ -f $state/failed && $(< "$state/failed") == "$3" ]]; then
            if [[ -f $told && $(< "$told") == "$3" ]]; then
                echo skipped
            else
                mkdir -p "${told%/*}"
                echo "$3" > "$told"
                echo failed
            fi
        # Launcher commands such as create and backup also work while no container runs.
        elif [[ -n $(podman ps --quiet) ]] || pgrep -u "$EUID" -f 'scripts/[a-z_]+\.py' > /dev/null; then
            echo busy
        elif [[ -f $state/previous && $(readlink -f "$profile") == "$3" ]]; then
            echo installed
        else
            echo ready
        fi
        ;;
    install)
        zstd -dc -- "$2" | nix-store --import > /dev/null
        mkdir -p "$state"
        rm -f "$state/tried"
        readlink "$profile" > "$state/previous"
        nix-env --profile "$profile" --set "$3"
        sync
        ;;
    confirm)
        previous=$(< "$state/previous")
        rm -f "$state/previous" "$state/tried"
        sync
        # Keep this system and the one before it.
        for link in "$profile"-*-link; do
            [[ ${link##*/} == "${previous##*/}" || ${link##*/} == "$(basename "$(readlink "$profile")")" ]] || rm "$link"
        done
        nix-store --gc > /dev/null
        ;;
    *) exit 2 ;;
esac
