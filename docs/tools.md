# Tools and integrations

## Included tools

The base image ([images/dev/Dockerfile](../images/dev/Dockerfile)) puts user bin directories on `PATH`, sets npm's global prefix to `~/.local` so user-level installs and updates work without root, and disables telemetry and update notifiers for the bundled tools. Every sandbox includes:

- **Toolchains and core CLI:** .NET 10, Node 24 + TypeScript, Python 3.14 + `uv`, `gh`, `git`, `build-essential`, `openssh-client`, `curl`, `jq`, `ripgrep`, `fd`, `vim`, `nano`, `bat`, `fzf`, `htop`, `tmux`, `tree`, `zoxide`, `zsh`, and `lazygit`.
- **Python and uv:** Update `uv` with `uv self update`, or install side-by-side interpreters with `uv python install 3.11`.
- **Host SSH config:** Pinned [OpenSSH entry](#shared-ssh-access-and-remote-editors) maintained per sandbox.
- **Sandbox-local GNOME Keyring:** Private Secret Service unlocked on `start`. Check with `sandbox keyring status`, or replace a locked store with `sandbox keyring reset --confirm`.

## Optional modules

Select modules in the `sandbox create` checklist, or pass `--options a,b` to add to the default-on modules. Built-in coding agents use GitHub Copilot and need an overlay (for example under `local/options/` or `company/options/`; see [granting more access](../policy/README.md#grant-more-access)) to grant Copilot API access. Each module's README covers sign-in, updates, host companion setup, and policy notes.

| `id` | Provides |
| --- | --- |
| [`bun`](../scripts/creation_options/bun/README.md) | Bun runtime |
| [`rust`](../scripts/creation_options/rust/README.md) | Rust toolchain |
| [`go`](../scripts/creation_options/go/README.md) | Go toolchain |
| [`azure-cli`](../scripts/creation_options/azure-cli/README.md) | Azure CLI, Azure DevOps, resource inventory and KQL queries |
| [`host-login`](../scripts/creation_options/host-login/README.md) | Host Azure CLI and GitHub CLI sign-ins via gateway-held tokens |
| [`playwright`](../scripts/creation_options/playwright/README.md) | System libraries and download grants for project-managed headless Chromium and Firefox |
| [`omp`](../scripts/creation_options/omp/README.md) | Oh My Pi coding agent |
| [`pi`](../scripts/creation_options/pi/README.md) | Pi coding agent |
| [`prime-agent`](../scripts/creation_options/prime-agent/README.md) | Prime Agent |
| [`opencode`](../scripts/creation_options/opencode/README.md) | OpenCode CLI and desktop integration |
| [`openchamber`](../scripts/creation_options/openchamber/README.md) | OpenChamber browser and desktop UI for OpenCode |
| [`paseo`](../scripts/creation_options/paseo/README.md) | Paseo browser and desktop UI for coding agents |
| [`t3`](../scripts/creation_options/t3/README.md) | T3 Code browser and desktop UI |
| [`herdr-cli`](../scripts/creation_options/herdr-cli/README.md) | Herdr terminal server |
| [`herdr-app`](../scripts/creation_options/herdr-app/README.md) | Herdr desktop integration |
| [`orca`](../scripts/creation_options/orca/README.md) | Orca desktop integration |

Overlay modules (`company/options/`, `local/options/`, `--option-dir`) appear in the same checklist; see [creation-options.md](creation-options.md) (including [host MCP servers](creation-options.md#host_mcp)).

## Host integrations

### Browser sign-in

Enabled by default on Windows, direct WSL 2, and macOS; skipped on native Linux. Windows and direct WSL 2 require the Windows **OpenSSH Client** optional feature (direct WSL 2 also needs default WSL interop). Reconnects automatically across restarts and dropped connections.

Manage with `sandbox browser status`, `disable`, and `enable`. When a sandbox tool requests a browser, the host prompt defaults to **No** and shows the origin, sandbox, URL, and any callback port—approve only requests you initiated. Temporary callback forwards expire after three minutes or on `stop`/`remove`.

### Shared SSH access and remote editors

Run `sandbox ssh-config --install` once on the host (on Windows, keep personal files out of `%USERPROFILE%\.ssh\openshell-dev-sb\`). Each sandbox gets a pinned alias `openshell-NAME` (`sandbox status` shows it). Connecting starts a stopped sandbox unless you run `sandbox autostart disable`.

- **VS Code Remote - SSH:** Install the [Remote - SSH extension](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-ssh), add these host `settings.json` keys so VS Code uploads its server over SSH, then connect to `openshell-NAME` (Linux) and open `/sandbox`:

  ```json
  {
    "remote.SSH.localServerDownload": "always",
    "remote.SSH.useExecServer": false
  }
  ```

- **Zed:** Add to `ssh_connections` in local Zed settings and open `/sandbox` under **Remote Projects**:

  ```json
  {
    "ssh_connections": [
      {
        "host": "openshell-NAME",
        "upload_binary_over_ssh": true,
        "projects": [{ "paths": ["/sandbox"] }]
      }
    ]
  }
  ```

### Background servers (`sandbox serve`)

Run `sandbox serve PROGRAM` on the host to start a module's server detached on sandbox loopback, forward its port to host loopback, and print the host URL and recent log (`sandbox serve` lists programs; `--logs`, `--restart`, and `--stop` manage them). Started servers restart with the sandbox until stopped. Host companion apps are covered in each module's README.

## .NET SDKs and workloads

Every sandbox starts with a user-owned SDK at `/sandbox/.local/share/dotnet` (`$DOTNET_ROOT`), which persists across restarts, backups, restores (same architecture), and upgrades. .NET uses IPv4 only inside the sandbox, so reach local services on `localhost` or `127.0.0.1` rather than `[::1]`.

The [network baseline](../policy/README.md) allows `dotnet-install.sh`, `dotnet workload install`/`update`, and read-only public NuGet. Install additional SDKs side by side with `bash dotnet-install.sh --azure-feed https://builds.dotnet.microsoft.com/dotnet --install-dir "$DOTNET_ROOT" --no-path --version VERSION` (download the script from `https://builds.dotnet.microsoft.com/dotnet/scripts/v1/dotnet-install.sh`, and pass `--skip-non-versioned-files` when adding an older SDK). Add private feed hosts through a [module](../policy/README.md#grant-more-access).
