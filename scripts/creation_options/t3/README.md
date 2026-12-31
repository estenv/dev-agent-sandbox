# T3 Code (`t3`)

T3 Code browser and desktop UI ([Dockerfile](Dockerfile), [option.json](option.json), [settings.json](settings.json)).

- **Update:** `t3 update [VERSION]`. Overlays changing `T3CODE_HOME` must extend `t3_release_read` with `<new home>/runtime/versions/*/t3`.

## Use

On the host, run [`sandbox serve t3`](../../../docs/tools.md#background-servers-sandbox-serve). Treat the printed pairing URL as a credential; issue another with `t3 pair` in `sandbox shell`. To use OpenCode, select both `t3` and [`opencode`](../opencode/README.md) and leave OpenCode's **Server URL** blank. After `az login` with [`azure-cli`](../azure-cli/README.md), pick up Azure DevOps in **Settings → Source control & issues → Azure DevOps → Rescan**.

## T3 Code desktop app on the host

Desktop runs outside sandbox policy. Pair it with `t3 pair` in `sandbox shell`—do not use the startup URL, which expires after an hour and cannot be renewed.

**Turn off the app's local environment** so it does not run an unsandboxed host server or send telemetry:

1. Turn off **Settings → Local environment**, or
2. Set `"localEnvironmentEnabled": false` in `.t3/userdata/desktop-settings.json` in your host home directory (`%USERPROFILE%` on Windows), and
3. Optionally set `DO_NOT_TRACK=1`, `T3CODE_TELEMETRY_ENABLED=false`, and `T3CODE_OTEL_SDK_DISABLED=true` in the host environment before launching.
