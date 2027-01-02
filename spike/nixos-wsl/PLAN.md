# Plan: replace the Podman machine with our own NixOS WSL distro

Status: feasibility proven on GitHub's Windows runner. Phase 1 is done: the
Windows launcher test and the full live suites pass without Podman on Windows. Phase 2 works in CI, with some tests left. Next is a real PC.
All work stays on the `nixos-wsl-spike`
branch. Merging to `main` is not considered until the maintainer has used it for about a week of real work (Phase 3).

## Goal

On Windows, replace `podman machine` (a Fedora WSL distro that is never updated) with a NixOS WSL distro that this
project builds, tests and updates in place. Users no longer install Podman on Windows.

What changes and what does not:

| Part | Change |
| --- | --- |
| Windows launcher `sandbox.ps1` | Talks to `wsl.exe` only; no `podman.exe` |
| WSL distro | Our NixOS image instead of Podman's Fedora image |
| Rootless Podman, OpenShell gateway, supervisor | Same, inside the distro |
| Ubuntu sandbox image and modules | Same. Vendor installers, VS Code Server and prebuilt binaries need its layout |
| Commands, names, `/sandbox` | Same |

The number of runtime layers stays the same. The gain is a host we control: pinned, tested, updatable without rebuilding
sandboxes, and independent of `podman.exe` changes (Podman plans to drop machines created by 6.1 or earlier in 7.0:
<https://github.com/podman-container-tools/podman/issues/30115>).

## Evidence so far

Runs on `windows-latest`, WSL 3.0.5, kernel 6.18.58:
[live suites](https://github.com/estenv/dev-agent-sandbox/actions/runs/53302477085),
[recovery](https://github.com/estenv/dev-agent-sandbox/actions/runs/53305202101).

| Check | Result |
| --- | --- |
| `core`, `keyring`, `upgrade` | Passed (434s, 114s, 220s) |
| All 16 modules | Passed (1055s) |
| 3 distro restarts, 3 WSL shutdowns | Files and egress policy intact |
| 6 starts beside an Ubuntu distro with UID 1000, both orders | Passed |
| NixOS 26.05 to 26.11, Podman 5.8.11 to 6.2.1 | Passed in 65s, sandbox kept |
| Update without Podman; update that cannot boot | Both returned to the previous system |

- Sizes: image 380-390 MB; compressed update between the two releases 380 MB.
- The full live suites passed again on the image with the boot guard, started from PowerShell, in
  [run 53318623398](https://github.com/estenv/dev-agent-sandbox/actions/runs/53318623398).
- Each rollback case has passed twice. The last "still updates after rollbacks" check reinstalled the same version.
- Two distros that share UID 1000 also worked here, so avoiding that clash is not an argument for the switch.
- `live-windows.ps1` covers `sandbox.ps1`, Windows OpenSSH, browser sign-in and host MCP servers.
- **Not tested:** real PCs, sleep, VPN, proxies, managed Windows, SSH after a host update, old and new hosts side by side.

## Decisions

| Topic | Decision |
| --- | --- |
| Migration | Clean cutover, no compatibility code (next section) |
| Distro name | `openshell-dev-sb`; the old one is `podman-openshell-dev-sb`, so both can exist |
| Guest user | `sandbox`, UID 1717, lingering, passwordless sudo as in the Podman machine |
| Updates | Install, restart, confirm. Never switch the running system |
| Rollback | `boot-guard.sh` runs as `/sbin/init`; an unconfirmed system gets one boot |
| Nix on user machines | Never builds or evaluates; it only imports prebuilt systems |
| Trust | SHA-256 pinned in the checkout, like the existing pins |
| macOS | Dropped at cutover |
| Native Linux | Kept for development and CI, no longer documented as supported |
| Users' own WSL distros | No longer supported |

Why updates restart the distro: switching live and then back left the user's Podman socket dead while `podman info`
still worked. Health checks must therefore go through the socket. NixOS-WSL's `wsl --system` recovery command also
fails for a distro that cannot boot, so recovery has to happen inside it.

## Migration: clean cutover

| Option | Cost | Verdict |
| --- | --- | --- |
| **A. Clean cutover.** Keep the old checkout for the old sandbox; move with `backup` and `restore` | Documentation and two small isolation changes | **Chosen** |
| B. One-time `migrate` command that also carries keyring keys and settings | Roughly 150 lines plus Windows tests, all thrown away later | Only if A proves painful |
| C. Launcher supports both hosts | Two code paths and a doubled Windows test matrix | Rejected |

A costs almost nothing because archives are independent of the host:

```powershell
# In the old checkout
.\sandbox.ps1 backup
# In the new checkout
.\sandbox.ps1 restore --name work C:\path\to\dev-20270110-0930.tar.gz
```

What users must know:

- **Kept:** everything in `/sandbox`, including user-installed tools.
- **Not kept:** the keyring unlock key lives in the old distro, so the restored keyring is locked. Run
  `keyring reset --name work --confirm` and sign in again. Modules, limits and forwards are chosen again.
- Keep the old checkout at a tag made just before the cutover (for example `podman-final`), and do not update Podman to 7.
  The old sandbox gets no more fixes, including policy changes.
- After checking the new sandbox, remove the old one with `podman machine rm openshell-dev-sb`. This deletes every
  workspace in it.

Isolation changes needed so that both can be installed at once:

1. **Windows SSH folder.** `write_windows_ssh` deletes configs it does not manage, so both launchers would delete each
   other's files in `.ssh\openshell-dev-sb`. Use a new folder in `windows_guest.WINDOWS_SSH_DIR`, such as
   `openshell-sandbox`.
2. **SSH alias.** Both use `openshell-NAME`, and OpenSSH takes the first match. Document using a different name while
   both exist, as in the example above.

To verify: WSL distros should share one network namespace, so port checks and the abstract-socket lock in
`state.reserve_host_services` should cover both hosts. Test a forward and a gateway in each at the same time.

## Phase 1: `sandbox.ps1` on NixOS, existing Windows tests passing

**Done when** `tests/lifecycle/live-windows.ps1` passes on `windows-latest` with NixOS and no Podman installed, without
weakening its checks. It passed in
[run 53312550638](https://github.com/estenv/dev-agent-sandbox/actions/runs/53312550638) (451s).

### 1.1 Host image

Keep files in `spike/nixos-wsl/` until Phase 4, then move them to `host/`.

- [x] Add `sandbox-host-run` to `/bin` (`wsl.extraBin`): set `PATH=/run/wrappers/bin:/run/current-system/sw/bin`, set
      `XDG_RUNTIME_DIR`, wait for the Podman socket, ensure the keep-alive, then `exec "$@"`.
      `wsl.exe --exec` skips the login shell; the spike only worked because it used `bash -l`.
- [x] Keep-alive: WSL stops a distro with no session, and systemd services do not count. Podman's bootstrap runs
      `nohup sleep infinity` from a `wsl.exe` session; do the same, once per boot.
- [x] Confirm updates from a service in the distro, not from PowerShell. A distro can also be started by SSH, and an
      update that is healthy but never confirmed would be rolled back at the next boot.
- [x] Check that Windows programs start from a non-login process (`cmd.exe`, `powershell.exe`). Browser sign-in, host
      MCP servers and host sign-in need this. NixOS-WSL has open `binfmt` issues (#1109, #1135).

### 1.2 Launcher

- [x] `sandbox.ps1`: replace the Podman client and machine code.
  - Distro exists: `wsl --list --quiet`. Running: `wsl --list --running --quiet`. Set `WSL_UTF8=1`.
  - Create: check WSL is at least 2.5.1 (Podman's own minimum, for cgroup v2), create the target folder (`--import`
    fails without it), `wsl --import`, then a health check.
  - Hold a named mutex around creation. Unregister only a distro that this run created and that failed its first check.
  - Keep: inspection never creates or starts the distro; help works without WSL; `disk` reports the VHD size.
  - Run everything through `/bin/sandbox-host-run`.
  - Phase 2 replaced the image path variable with `release.json`; `OPEN_SHELL_DEV_SB_HOST_RELEASE` names another one.
- [x] `scripts/windows_guest.py`: new SSH folder; `ProxyCommand` through `sandbox-host-run`; wording.
- [x] **Python path in generated SSH configs.** `state.ssh_entry` and `ssh_config` store `sys.executable`. If that is a
      `/nix/store` path, SSH breaks after an update once the old system is cleaned up. It must be
      `/run/current-system/sw/bin/python3`, and it is, because `sandbox-host-run` finds Python through `PATH`.
      `live-windows.ps1` checks the Windows config for store paths. Connecting after a real update is a Phase 2 test.
- [x] `scripts/browser_bridge.py`: `MANAGED_DISTRO`.
- [x] `scripts/sandbox.py`: Windows wording in `disk_usage` (around line 206) and prerequisites. Leave macOS code alone
      until Phase 4, so that changes stay easy to review.

### 1.3 Tests

- [x] `tests/lifecycle/live-windows.ps1`: replace `podman.exe machine` calls with `wsl.exe` equivalents; `machine stop`
      becomes `wsl --terminate`. Keep every behaviour check.
- [x] `tests/lifecycle/live-windows-full.ps1` and `windows_suites.py`: new distro name; drop the `dnf` step, as the image
      includes `jq` and util-linux.
- [x] `tests/lifecycle/test_windows_guest.py` and other unit tests: names, folder, proxy command.
- [x] `.github/workflows/nixos-wsl-spike.yml`: add jobs for `live-windows.ps1` and, on request, the full suites. Keep the
      `recovery` job. Remove Podman from the runner's `PATH` or do not install it.
- [x] Update the "Windows live boundary" rule in `AGENTS.md` on this branch: it names the Podman machine.

### 1.4 Order of work

1. Image changes, then a quick CI job for `sandbox-host-run`, the keep-alive and Windows interop.
2. `sandbox.ps1` and guest changes until `setup`, `create` and `shell` work.
3. Work through `live-windows.ps1` step by step: SSH, sftp, upload, modules, MCP, sign-in, restart, backup, upgrade.
4. Repeat the full suites and the recovery job on the final image, which then includes the boot guard.

## Phase 2: delivery and updates

**Done when** a fresh Windows PC needs only the checkout and WSL, and an installed host updates and rolls back through
`sandbox.ps1`.

- [x] `spike/nixos-wsl/release.json` (moves to `host/` in Phase 4), pinned in the checkout: host version, system store path, and URL, size and SHA-256 of both files.
- [x] Two release files per version: the image, and a compressed export of the **full** system. The spike's update holds
      only the difference from one version, which fails for users who skip versions. Import ignores paths already present.
- [x] Publish on GitHub releases under `host-v*` tags. Not `v*`, which runs every live test. Limit is 2 GiB per file.
- [x] Update when the checkout pins a newer version and no sandbox runs; otherwise print one line and continue.
      Never stop a user's sandbox to update.
- [x] After a rollback, remember the failed version, tell the user once, and do not retry it on every command.
- [x] Verify the SHA-256 before import.
- [x] Resume or retry downloads, check free disk space, and delete files afterwards.
- [x] Clean up: keep the current and previous systems, remove older ones. Never remove the system that a rollback needs.
- [x] Tests in [run 53333190300](https://github.com/estenv/dev-agent-sandbox/actions/runs/53333190300): an update waits for a
      running sandbox, an interrupted install leaves the host as it was, Windows OpenSSH starts the updated host, older
      systems are removed, a version is skipped, and an unhealthy and an unbootable update roll back. The run published
      `host-v2`, the first pinned release.
- [ ] Tests still missing: resume a real GitHub download, full disk, a company proxy, kill WSL during the trial boot, and
      10 repeats of both rollbacks.
- [ ] Podman storage: a rollback restores software, not data. For each Podman minor or major change, test that the
      previous Podman still opens the storage. If not, say so in the release and require a backup first.

`boot-guard.sh` is the one part that cannot roll itself back. Keep it tiny, and treat any change as needing the full
recovery suite.

## Phase 3: real use (gate for `main`)

The maintainer uses it as the daily sandbox for about a week, with real projects, next to the old one.

Before starting: back up, and use a different sandbox name from the old one.

- [ ] Windows reboot, sleep and resume, hibernate; clock correct afterwards (NixOS-WSL disables `timesyncd`)
- [ ] VPN on and off, company proxy or TLS inspection if used, switching networks
- [ ] VS Code or Zed over SSH, including a connection that cold-starts the distro
- [ ] Browser sign-in with real accounts, `localhost` callbacks, host MCP servers, host sign-in
- [ ] Beside another WSL distro and Docker Desktop, if installed
- [ ] One real host update and one deliberate rollback during the week
- [ ] `sandbox upgrade`, `backup` and `restore`
- [ ] Memory, disk growth and start time compared with the old setup
- [ ] At least one more PC, ideally company-managed, before other users switch

**Stop if** the user session or Podman socket is unreliable after sleep or reboot, the distro loses data, or a managed PC
blocks importing custom WSL distros without a workable alternative. Going back is easy: `main` and the old sandbox are
untouched.

## Phase 4: cutover

1. Tag the last Podman version (`podman-final`).
2. Move `spike/nixos-wsl/` to `host/`; fold the spike workflow into `live-tests.yml` with a `recovery` job.
3. Drop macOS: `scripts/macos_browser.py`, `tests/macos/`, `test_macos_browser.py`, `docs/macos.md`, its diagram, the CI
   job, and the `darwin` branches in `sandbox.py`, `openshell_cli.py` and `browser_bridge.py`. About 1,500 lines in whole
   files alone.
4. Drop browser handoff for users' own WSL distros. First check that the Linux suites do not depend on it.
5. Existing sandbox state starts fresh in the new distro, so review compatibility code for old records
   (`tests/lifecycle/records/oldest`). Remove only what nothing else needs; Linux development sandboxes may still use it.
6. Documentation: `README.md` (no Podman on Windows, migration steps), `docs/security.md`, `docs/workspace-recovery.md`,
   `docs/tools.md`, `tests/AGENTS.md`, and diagrams.
7. `AGENTS.md`: platforms, in-use policy, Windows live boundary, portability (Bash 3.2 and BSD rules go), and host updates.
8. Merge, tag and release after the full live suites pass. Help each user move.

## Phase 5: upkeep

- [ ] Scheduled job that updates `flake.lock`, builds, and runs the live and recovery suites. A person releases it.
- [ ] Monthly host releases, plus extra ones for serious Podman, runtime or systemd vulnerabilities.
- [ ] Move to each new NixOS release (May and November) before the previous one loses support.
- [ ] Users receive host updates only when they update their checkout. Decide later whether to add an update check.

Not covered by host updates: the WSL kernel (`wsl --update`), the sandbox image (`sandbox upgrade`), and the pinned
OpenShell version. Separately, `AGENTS.md` says the next OpenShell version drops the Podman driver. It moved to
<https://github.com/ai-openshell/desktop>, so that rule should be reviewed on its own.

## Answered questions

- Host images may be published as `host-v*` prereleases on the public repository before the merge. Delete them and their
  tags (`gh release delete TAG --cleanup-tag`) once the cutover replaces them.
- The maintainer has a company-managed Windows PC with administrator rights and has imported a custom distro there before.

## Notes for continuing this work

- **Files:** `flake.nix` (images and updates), `update.sh`, `boot-guard.sh`, `health.sh`, `guest.sh` and `test.ps1`
  (Windows test), `.github/workflows/nixos-wsl-spike.yml`.
- **CI:** every push to this branch runs the workflow; add `[skip ci]` for documentation. The host test runs only
  `run` by default. Put `[recovery]` or `[full]` in the commit message to add the restart and update tests or the live suites,
  and `[publish]` to make the built host downloadable once the tests pass. A manual trigger would need the
  workflow on `main`.
- **Logs:** `gh api --allow-escape-sequences repos/estenv/dev-agent-sandbox/actions/jobs/ID/logs`.
- **Local builds:** Nix is not needed on the development machine. Run `docker.io/nixos/nix` in Podman with
  `NIX_CONFIG="experimental-features = nix-command flakes"` and build `path:/f#new`, with this folder mounted at `/f`.
- **Local limits:** a NixOS VM under KVM ran the Linux suites, but WSL behaviour can only be tested on Windows.
- **Checks before pushing:** `bash tests/verify.sh`, `bash tests/run-unit.sh`, shellcheck on these scripts, actionlint on
  the workflow, and a PowerShell parse check of `test.ps1`. `verify.sh` does not cover this folder.
- Quoting: use `wsl.exe --exec`, not `--`, or the distro's shell expands the arguments first.
