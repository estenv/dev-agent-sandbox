# OpenChamber (`openchamber`)

OpenChamber browser and desktop UI for [OpenCode](../opencode/README.md) ([option.json](option.json), [settings.json](settings.json)).

1. In the sandbox, run `opencode auth login` → GitHub Copilot.
2. On the host, run [`sandbox serve openchamber`](../../../docs/tools.md#background-servers-sandbox-serve) and open the printed URL (no password needed; you can leave `sandbox serve opencode` stopped).

- **Update:** `npm install --global @openchamber/web@latest` in the sandbox, then `sandbox serve openchamber --restart` on the host.
- **Notes:** Update checks (`POST /v1/update/check`) send version and platform details even with usage reporting off. `models.dev` stays blocked, so the UI may omit model limits and pricing.

## OpenChamber Desktop on the host

Desktop runs outside sandbox policy. Turn off **Settings → General → Send anonymous usage reports**.

Selecting a default remote in **Settings → Remote Instances** still lets Desktop start its built-in server. To skip it and connect straight to the sandbox, start `sandbox serve openchamber` first, then launch Desktop from a shell with the printed host URL:

```powershell
$env:OPENCHAMBER_SERVER_URL = 'http://127.0.0.1:3000'
$env:OPENCHAMBER_SKIP_LOCAL_SERVER = '1'
$env:DO_NOT_TRACK = '1'
```
