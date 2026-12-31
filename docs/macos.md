# macOS (experimental)

macOS support is experimental: the launcher has run sandboxes on macOS, but not yet with the Podman machine and development image that a real Mac uses.

**Requirements:** an Apple Silicon Mac running macOS 14 or later, plus [Homebrew](https://brew.sh) `podman` (Podman 6 or later) and `python` (Python 3.11+; the system `/usr/bin/python3` is too old). Intel Macs aren't supported.

```sh
brew install podman python
./sandbox create
./sandbox shell
```

`./sandbox` runs natively on macOS. The gateway and sandboxes run in a dedicated rootless Podman machine, `openshell-dev-sb`, which the first `create` sets up for you. This first run downloads the machine image.

![The launcher and OpenShell CLI run on macOS. The CLI connects over mTLS to the gateway in the Linux Podman machine, which relays shell and port-forwarding sessions through the supervisor to the sandbox.](images/setup-macos.svg)

- **Memory:** the machine gets half your physical memory. To change it, run `podman machine stop openshell-dev-sb`, then `podman machine set --memory MIB openshell-dev-sb`.
- **One machine at a time:** Podman on macOS runs only one machine. If another is running, commands that need the machine stop and tell you to run `podman machine stop NAME`. They never stop it for you.
- **Stopping:** `sandbox stop` leaves the machine running; after stopping every sandbox, `sandbox stop --machine` stops it to free its memory.
- **Workspaces:** they live in the machine, so [back them up](workspace-recovery.md#backup) before removing or resetting it.
- **Everything else** works as on Linux: SSH config, VS Code Remote - SSH, `forward`, `serve`, `backup` and `restore`. [Browser sign-in](tools.md#browser-sign-in) runs natively on the Mac, not in the Podman machine.

To report a problem, include the command output, `sandbox logs --gateway`, and `podman machine inspect openshell-dev-sb`.
