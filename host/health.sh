# Succeed once rootless Podman answers through the user's socket, which the gateways use.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
for (( second = 0; second < 60; second++ )); do
    if [[ $(timeout 10 podman --url "unix://$XDG_RUNTIME_DIR/podman/podman.sock" info \
        --format '{{.Host.Security.Rootless}}' 2>/dev/null) == true ]]; then
        printf 'healthy after %ss: host %s, NixOS %s, podman %s, WSL kernel %s\n' "$second" \
            "$(< /etc/sandbox-host-version)" "$(nixos-version)" "$(podman version --format '{{.Client.Version}}')" "$(uname -r)"
        exit 0
    fi
    sleep 1
done
echo 'unhealthy: the rootless Podman socket does not answer' >&2
exit 1
