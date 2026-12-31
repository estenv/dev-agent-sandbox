# Orca (`orca`)

Remote Orca Server in the sandbox for the Orca desktop app ([install](install), [option.json](option.json)).

- **Use:** Run [`sandbox serve orca`](../../../docs/tools.md#background-servers-sandbox-serve) on the host—treat the printed pairing URL as a credential (issue another with `orca-ide pair --address 127.0.0.1:HOST_PORT` in `sandbox shell`). In Desktop, open **Settings → Remote Orca Servers → Add server** and paste the URL. Install and sign in to agent CLIs inside the sandbox. Keep the host app within one minor version of the server.
- **Update:** In-process updates are blocked; run `orca-server-update latest` (or a `VERSION`) in the sandbox, then `sandbox serve orca --restart` on the host.

## Host app

Desktop runs outside sandbox policy. Download the build from the [GitHub release](https://github.com/stablyai/orca/releases) and verify its SHA-256 digest. Turn off **Settings → Privacy → Share anonymous usage data**, or launch with `ORCA_TELEMETRY_DISABLED=1` and `ORCA_DIAGNOSTICS_DISABLED=1`.
