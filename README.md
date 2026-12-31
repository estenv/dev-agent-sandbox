# Linux development sandbox

A practical Linux development sandbox with a persistent `/sandbox` workspace and standard .NET 10, Node 24/TypeScript, and Python 3.14 toolchains—independent of any AI agent.

- **Safer by default:** Each sandbox runs behind an authenticated local OpenShell gateway. Host files, host credentials, the Podman socket, and peer workspaces stay outside the sandbox, and unlisted outbound access is denied by the [network policy](policy/README.md).
- **User-owned interior:** Inside `/sandbox`, you can freely install, configure, and update tools as the sandbox user.
- **Modular creation options:** Optional agents, runtimes, and IDE/terminal integrations are applied at creation as [customization modules](docs/creation-options.md).
- **Coding agents assume GitHub Copilot:** The optional agents are preconfigured to use only Copilot models. The built-in network policy does not allow any model provider, including Copilot, so add a [policy module](policy/README.md#grant-more-access) that grants access to your Copilot endpoints (typically `github.com`, `api.github.com`, and `*.githubcopilot.com`, or your GitHub Enterprise host and its `api.` / `copilot-api.` subdomains). To use another provider, also change the agent's settings in the sandbox.

![Sandbox architecture: on Windows, sandbox.ps1 runs the launcher in a WSL2 Podman machine; your tools reach the sandbox only through the OpenShell gateway over mTLS, and the supervisor allows only approved outbound hosts](docs/images/setup.svg)

## Quickstart

### Windows (PowerShell)

Install [Podman for Windows](https://podman.io/docs/installation#windows) 6 or later (update an older version first) with the WSL 2 backend, open PowerShell in the repository folder, and run:

```powershell
.\sandbox.ps1 create
.\sandbox.ps1 shell
```

The first `create` prepares a dedicated rootless Podman machine (`openshell-dev-sb`) and leaves existing machines alone. Python runs inside WSL 2. To prepare and check the machine separately, run `.\sandbox.ps1 setup`. The machine holds your workspaces, so [back them up](docs/workspace-recovery.md#backup) before removing or resetting it.

For browser sign-in, enable the Windows OpenSSH Client optional feature. If PowerShell blocks local scripts, use `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\sandbox.ps1 create` and substitute `shell` for `create` to connect.

On all platforms, accept the suggested name (`dev`) or choose your own, select optional modules in the checklist, and confirm the CPU and memory limits. For scripted creation, use `--options a,b` to add module IDs to the defaults.

### Linux and existing WSL 2 distros

**Prerequisites:** Linux x86-64 or arm64, Bash, Python 3.11+, OpenSSH (`ssh`), and rootless Podman with an active user socket (`systemctl --user enable --now podman.socket`). Sandboxes require Landlock (Linux 6.2 or later with `landlock` in the kernel's `lsm=` list); without it, `create` fails and shows OpenShell's reason.

```sh
./sandbox create
./sandbox shell
```

### Host differences

Windows and existing WSL 2 distros hand off browser sign-in to Windows; [native Linux](docs/images/setup-linux.svg) skips desktop handoff; [Apple Silicon macOS](docs/macos.md) (experimental) runs a dedicated Linux Podman machine with native macOS browser handoff.

## Daily workflow

Clone repositories under `/sandbox` from the sandbox shell. Your files survive stops and restarts, and opening a shell starts the sandbox automatically—even after a reboot.

Run these commands on the host. Use `.\sandbox.ps1` for `sandbox` in PowerShell or `./sandbox` on Linux, WSL 2 and macOS.

| Task | Command |
| --- | --- |
| Open a shell | `sandbox shell` |
| Check all sandboxes | `sandbox status` |
| Copy a local folder into `/sandbox` | `sandbox upload ./my-folder` |
| Reach a local server running in the sandbox | `sandbox forward 3000` |
| Run a module's server, such as T3 Code | `sandbox serve t3` |
| Investigate blocked requests | `sandbox logs --denied` |
| [Back up the workspace](docs/workspace-recovery.md#backup) | `sandbox backup` |
| Stop work and keep your files | `sandbox stop` |

If you have several sandboxes, use `sandbox use NAME` to change the default. Run `sandbox --help` for more commands.

To open `/sandbox` in VS Code or Zed, follow the [SSH setup guide](docs/tools.md#shared-ssh-access-and-remote-editors). For [browser sign-in](docs/tools.md#browser-sign-in), approve only requests you initiated.

Updating this checkout updates the launcher. Existing sandboxes keep their installed environment and network policy. Run [`sandbox upgrade policy`](policy/README.md#grant-more-access) to apply new network grants in place, or [`sandbox upgrade`](docs/workspace-recovery.md#upgrade) to refresh the image and tools or change modules.

## Guides

- [Tools, optional modules, and host integrations](docs/tools.md) (module index; details in each module's README)
- [Network policy and package baselines](policy/README.md)
- [Security model, trade-offs and recovery](docs/security.md)
- [Sandbox inventory, cleanup, and workspace recovery](docs/workspace-recovery.md)
- [Authoring custom creation options](docs/creation-options.md)

If your checkout includes an organization's `company/` folder, start with its `README.md`.
