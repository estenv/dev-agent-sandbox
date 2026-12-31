# Workspace backup and recovery

Workspace archives contain all of `/sandbox`, including checkouts, tool state, and sandbox-local credentials—store them privately. Keep the launcher's host state private too (`${XDG_STATE_HOME:-$HOME/.local/state}/openshell-dev-sb` or `DEV_SB_STATE`).

## Remove a sandbox

```sh
sandbox status --details
sandbox remove --dry-run
sandbox remove
```

Removal keeps the workspace for backup by default. To delete it permanently, pass `--delete-workspace` (preview with `--dry-run` first).

If Podman pruning deleted a stopped sandbox's containers (`gateway=missing`) but the workspace volume survived, run `sandbox backup`, `sandbox restore` under a new name, then `sandbox remove` on the old sandbox.

## Backup

```sh
sandbox backup [ARCHIVE]
```

On Windows and macOS, workspaces live in the dedicated `openshell-dev-sb` Podman machine—back up before removing or resetting it. Archives default to `NAME-YYYYMMDD-HHMM.tar.gz` in the current directory (existing files and symlinks are protected). Running sandboxes stop briefly for a consistent copy and restart automatically; stopped or retained workspaces stay offline.

## Restore

```sh
sandbox restore --name recovered dev-20261211-0930.tar.gz
sandbox shell
```

Choose a new name (even an empty registered workspace cannot be overwritten), modules, and limits. Restore extracts `/sandbox` before running module setup, preserving existing tools and user files.

**Locked keyring:** Restore reuses a matching unlock key from the current host state when available; otherwise it succeeds with the keyring locked. To replace it with an empty store, run `sandbox keyring reset --name recovered --confirm` and sign back into your tools.

## Upgrade

Run `sandbox upgrade` to rebuild the base image without cache (updating OS packages, Node, TypeScript, Python, and `gh`) or change modules. Upgrades preserve `/sandbox` (including .NET SDKs, `uv`, and user-installed tools), keyring key, declared forwards, background servers, and browser settings. Direct gateway policy edits are not carried over ([policy workflow](../policy/README.md#inspect-or-change-the-gateway-directly)).

- The checklist starts from your current selection; deselecting a module removes its grants and environment but leaves files under `/sandbox`. `--options a,b` adds modules without the checklist. CPU and memory limits are kept unless you pass `--cpus` or `--memory`.
- Only a ready replacement takes over the name and SSH alias. The original remains stopped as `NAME-previous` for inspection; ordinary removal is blocked on both during the trial.

Try the replacement with `sandbox shell`, back up anything you want to keep, then finish the trial before upgrading again (both support `--dry-run` and `--name NAME`):

- `sandbox upgrade finalize` — keeps the replacement and permanently deletes `NAME-previous`.
- `sandbox upgrade revert` — restores `NAME-previous` and permanently deletes the replacement (including trial changes).

## Failures and interrupted operations

- **Failure before publication** (during `create`, `restore`, or `upgrade`): unfinished work is discarded and existing sandboxes/defaults stay intact; fix the error and retry.
- **Failure during host setup after publication:** the sandbox stays registered (and `NAME-previous` stays intact on upgrade); fix the error and run `sandbox start NAME`.
- **Crash or interrupted cleanup:** inspect `sandbox status --details`. Unfinished creation or backup work recovers automatically on the next mutating command. Retry interrupted `upgrade finalize`, `upgrade revert`, or `remove` with the same flags (preview with `--dry-run`).
