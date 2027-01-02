# sandbox-host-run COMMAND [ARG...]: how Windows starts every command on this host, as /bin/sandbox-host-run.
# "wsl.exe --exec" skips the login shell, can arrive while the host still boots, and does not keep it running.
export PATH="/run/wrappers/bin:/run/current-system/sw/bin:$PATH"
export LANG="${LANG:-C.UTF-8}"
if (( EUID != 0 )); then
    export XDG_RUNTIME_DIR="/run/user/$EUID"
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    for (( attempt = 0; attempt < 300; attempt++ )); do
        [[ -S $XDG_RUNTIME_DIR/podman/podman.sock && -S $XDG_RUNTIME_DIR/bus ]] && break
        sleep 0.2
    done
    if (( attempt == 300 )); then
        echo 'sandbox: The sandbox machine did not finish starting. Run "wsl --terminate openshell-dev-sb", then retry.' >&2
        exit 1
    fi
    # WSL stops a distro without a Windows session, and systemd services do not count. One process holds the lock
    # until the distro stops.
    exec 9> "$XDG_RUNTIME_DIR/sandbox-keep-alive.lock"
    if flock -n 9; then
        nohup sleep infinity < /dev/null > /dev/null 2>&1 &
    fi
    exec 9>&-
fi
exec "$@"
