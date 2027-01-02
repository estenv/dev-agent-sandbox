# Linux development sandbox

A practical Linux development sandbox with a persistent `/sandbox` workspace and standard .NET 10, Node 24/TypeScript, and Python 3.14 toolchains—independent of any AI agent.

- **Safer by default:** Each sandbox runs behind an authenticated local OpenShell gateway. Host files, host credentials, the Podman socket, and peer workspaces stay outside the sandbox, and unlisted outbound access is denied by the [network policy](policy/README.md).
- **User-owned interior:** Inside `/sandbox`, you can freely install, configure, and update tools as the sandbox user.
- **Modular creation options:** Optional agents, runtimes, and IDE/terminal integrations are applied at creation as [customization modules](docs/creation-options.md).
- **Coding agents assume GitHub Copilot:** The optional agents are preconfigured to use only Copilot models. The built-in network policy does not allow any model provider, including Copilot, so add a [policy module](policy/README.md#grant-more-access) that grants access to your Copilot endpoints (typically `github.com`, `api.github.com`, and `*.githubcopilot.com`, or your GitHub Enterprise host and its `api.` / `copilot-api.` subdomains). To use another provider, also change the agent's settings in the sandbox.

![Sandbox architecture: sandbox.ps1 runs the launcher in a dedicated WSL 2 distro; your tools reach the sandbox only through the OpenShell gateway over mTLS, and the supervisor allows only approved outbound hosts](docs/images/setup.svg)

## Quickstart

You need x64 Windows with WSL 2.5.1 or later. Install it with `wsl --install --no-distribution`, or update it with `wsl --update`. Then open PowerShell in the repository folder and run:

```powershell
.\sandbox.ps1 create
.\sandbox.ps1 shell
```

Accept the suggested name (`dev`) or choose your own, select optional modules in the checklist, and confirm the CPU and memory limits. For scripted creation, use `--options a,b` to add module IDs to the defaults.

The first `create` downloads and prepares a dedicated WSL distro (`openshell-dev-sb`) and leaves your other distros alone. To prepare and check it separately, run `.\sandbox.ps1 setup`. The distro holds your workspaces, so [back them up](docs/workspace-recovery.md#backup) before removing it.

For browser sign-in, enable the Windows OpenSSH Client optional feature. If PowerShell blocks local scripts, use `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\sandbox.ps1 create` and substitute `shell` for `create` to connect.

### Your own WSL 2 distro

You can also run `./sandbox` instead of `.\sandbox.ps1` inside your own x64 WSL 2 distro. It needs Bash, Python 3.11+, OpenSSH and rootless Podman with an active user socket (`systemctl --user enable --now podman.socket`), and you keep these up to date yourself.

## Daily workflow

Clone repositories under `/sandbox` from the sandbox shell. Your files survive stops and restarts, and opening a shell starts the sandbox automatically—even after a reboot.

Run these commands in PowerShell. The guides shorten `.\sandbox.ps1` to `sandbox`.

| Task | Command |
| --- | --- |
| Open a shell | `.\sandbox.ps1 shell` |
| Check all sandboxes | `.\sandbox.ps1 status` |
| Copy a local folder into `/sandbox` | `.\sandbox.ps1 upload .\my-folder` |
| Reach a local server running in the sandbox | `.\sandbox.ps1 forward 3000` |
| Run a module's server, such as T3 Code | `.\sandbox.ps1 serve t3` |
| Investigate blocked requests | `.\sandbox.ps1 logs --denied` |
| [Back up the workspace](docs/workspace-recovery.md#backup) | `.\sandbox.ps1 backup` |
| Stop work and keep your files | `.\sandbox.ps1 stop` |

If you have several sandboxes, use `.\sandbox.ps1 use NAME` to change the default. Run `.\sandbox.ps1 --help` for more commands.

To open `/sandbox` in VS Code or Zed, follow the [SSH setup guide](docs/tools.md#shared-ssh-access-and-remote-editors). For [browser sign-in](docs/tools.md#browser-sign-in), approve only requests you initiated.

Updating this checkout updates the launcher. If it brings a newer WSL distro, the first command after all sandboxes are stopped updates yours in place. Existing sandboxes keep their installed environment and network policy. Run [`sandbox upgrade policy`](policy/README.md#grant-more-access) to apply new network grants in place, or [`sandbox upgrade`](docs/workspace-recovery.md#upgrade) to refresh the image and tools or change modules.

## Guides

- [Tools, optional modules, and host integrations](docs/tools.md) (module index; details in each module's README)
- [Network policy and package baselines](policy/README.md)
- [Security model, trade-offs and recovery](docs/security.md)
- [Sandbox inventory, cleanup, and workspace recovery](docs/workspace-recovery.md)
- [Authoring custom creation options](docs/creation-options.md)

If your checkout includes an organization's `company/` folder, start with its `README.md`.
