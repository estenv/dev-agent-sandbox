# sandbox-host-update install CLOSURE SYSTEM | confirm (as root)
# An installed system runs after the next restart, which confirms it once it is healthy. Otherwise the restart after that
# returns to the previous system (boot-guard.sh), even if the new one cannot boot.
state=/var/lib/sandbox-host
profile=/nix/var/nix/profiles/system
case $1 in
    install)
        nix-store --import < "$2" > /dev/null
        mkdir -p "$state"
        rm -f "$state/tried"
        readlink "$profile" > "$state/previous"
        nix-env --profile "$profile" --set "$3"
        sync
        ;;
    confirm) rm -f "$state/previous" "$state/tried" ;;
    *) exit 2 ;;
esac
