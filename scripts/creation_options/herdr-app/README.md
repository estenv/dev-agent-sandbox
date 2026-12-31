# Herdr App (`herdr-app`)

User-owned Herdr Core in the sandbox for the Herdr desktop app ([Dockerfile](Dockerfile), [option.json](option.json)).

- **Update:** `hc update` in the sandbox.

## Host setup

1. Install the Herdr desktop app on the host and configure [shared SSH access](../../../docs/tools.md#shared-ssh-access-and-remote-editors) (`ssh openshell-NAME`).
2. In the app, open **Settings → Machines → Add machine**, pick the SSH alias, and open a space under `/sandbox`.

The host app runs outside sandbox policy and sends daily anonymous telemetry to `telemetry.herdr.dev` by default. Turn it off in **Settings → Privacy**, set `"telemetry": false` in `herdr-app/settings.json` under the host config directory, or launch with `HERDR_TELEMETRY=0` or `DO_NOT_TRACK=1`. Release-note media (`media.herdr.dev`) has no separate switch.
