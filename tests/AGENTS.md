# Developer verification

## Format, lint, type checks, and unit tests

On Linux or an explicitly selected WSL environment with Bash, `uv`, and Python 3.11+:

```sh
bash tests/verify.sh          # ruff, ty, shellcheck, and PowerShell syntax (pass --fix for ruff)
bash tests/run-unit.sh        # shared + overlay unit tests (no Podman or uv required)
```

Neither replaces Windows-host live verification. CI runs `tests/verify.sh --strict` (requiring `pwsh`).

## Stock image arm64 smoke test

On an x64 Linux host with QEMU user-mode emulation registered:

```sh
podman build --platform linux/arm64 --skip-unused-stages=false \
  -t localhost/openshell-dev-sb-dev:arm64-smoke -f images/dev/Dockerfile .
tar -C tests -cf - development | podman run --rm -i --platform linux/arm64 --network=none \
  --entrypoint /bin/sh localhost/openshell-dev-sb-dev:arm64-smoke -ec '
    tar -xf -
    /usr/local/libexec/openshell-dev-sb/install-dotnet
    /usr/local/libexec/openshell-dev-sb/install-uv
    sh development/run.sh
  '
```

## Live suites on Linux, direct WSL, and experimental macOS

- **Prerequisites:** [Linux/WSL sandbox prerequisites](../README.md#linux-and-existing-wsl-2-distros), `jq`, and util-linux `script` (for `core` and `keyring`). On [macOS](../docs/macos.md), run `brew install jq bash coreutils util-linux` and put GNU tools first on `PATH`.
- **Rules:** Confirm the active Podman environment is intended for testing, and run only one live suite at a time per host (including across `DEV_SB_STATE` directories and Windows-host checks). Failed cleanup retains test state for investigation. Running `live.sh` in a personal WSL distro does **not** verify the Windows launcher.

```sh
bash tests/lifecycle/live.sh                    # light egress probes (exit 2 = inconclusive)
bash tests/lifecycle/live.sh core               # routine regression
bash tests/lifecycle/live.sh modules opencode   # affected module (or overlay script path)
bash tests/lifecycle/live.sh keyring
bash tests/lifecycle/live.sh upgrade
bash tests/lifecycle/live.sh full               # all profiles
```

In GitHub Actions, pushing a `v*` tag runs every **Live Tests** job. To test before tagging, run the workflow manually with `linux` (default; not part of `all`) and optional `suites` (e.g., `core`, `modules opencode`).

## macOS on a hosted runner

The **Live Tests** workflow runs unit tests and [`tests/macos/`](macos) on a GitHub macOS runner using QEMU emulation (see script headers). Booting the real libkrun machine, virtiofs, and the full development image remain unverified on a Mac.

## Windows-host live verification

Run from Windows PowerShell in the repo checkout with Podman 6+ (WSL 2 backend) in a signed-in desktop session (leave dialogs and the console window alone; ensure no `WSLENV`-forwarded Podman override redirects the guest):

```powershell
.\tests\lifecycle\live-windows.ps1                         # sandbox.ps1 + Windows OpenSSH + browser sign-in
.\tests\lifecycle\live-windows-full.ps1                    # full Linux live suites inside the dedicated machine (~1h)
.\tests\lifecycle\live-windows-full.ps1 modules opencode   # subset of live.sh arguments
```

- Follow the Windows live boundary in [AGENTS.md](../AGENTS.md) (dedicated `openshell-dev-sb` machine only, never remove/reset the machine or user sandboxes, one live run at a time).
- On `live-windows.ps1` failure, investigate, then clean up with `.\sandbox.ps1 remove NAME --delete-workspace` for `win-check` and `win-restored`. If an upgrade is pending, run `.\sandbox.ps1 upgrade revert --name win-check` first.
- `live-windows-full.ps1` needs `jq` and util-linux `script` in the machine (prints the install command if missing) and shares machine memory with running sandboxes.
- In GitHub Actions, run **Live Tests** with `windows` (part of `all`) or `windows-full` (not part of `all`; supports `suites`).

Check manually when a change affects them:

- **Checklist and interactive shell:** `.\sandbox.ps1 create` and `.\sandbox.ps1 shell` (rendering, input, line editing, colors, resize).
- **Browser sign-in:** [desktop acceptance checks](lifecycle/test_browser_bridge.py) (real IdPs, two sandboxes, `localhost` callbacks, occupied ports, expiry, direct WSL).
- **Remote editors:** [VS Code and Zed setup](../docs/tools.md#shared-ssh-access-and-remote-editors) on a fresh workspace and after an editor update.
- **Retained workspace:** `.\sandbox.ps1 remove` without `--delete-workspace` still lists the workspace in `.\sandbox.ps1 status`.

Record the backend, commands, results, and any unverified coverage.
