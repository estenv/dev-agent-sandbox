# Herdr CLI (`herdr-cli`)

User-owned Herdr terminal server for a host Herdr client over SSH ([Dockerfile](Dockerfile), [option.json](option.json), [herdr.toml](herdr.toml)).

- **Update:** `herdr update`.

## Host setup

1. Install a compatible Herdr CLI on the host and configure [shared SSH access](../../../docs/tools.md#shared-ssh-access-and-remote-editors) (`ssh openshell-NAME`).
2. Run `herdr --remote openshell-NAME --session workspace` on the host.
