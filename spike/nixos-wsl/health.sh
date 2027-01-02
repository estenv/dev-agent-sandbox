# Succeed once rootless Podman answers through the user's socket.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
for (( second = 0; second < 60; second++ )); do
    if [[ -S $XDG_RUNTIME_DIR/podman/podman.sock ]] &&
        [[ $(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null) == true ]] &&
        systemctl --user is-active --quiet podman.socket; then
        printf 'healthy after %ss: host %s, NixOS %s, podman %s, WSL kernel %s\n' "$second" \
            "$(< /etc/sandbox-host-version)" "$(nixos-version)" "$(podman version --format '{{.Client.Version}}')" "$(uname -r)"
        exit 0
    fi
    sleep 1
done
echo 'unhealthy: rootless Podman did not become ready' >&2
exit 1
