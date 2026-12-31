# Authoring creation options

Creation options are trusted host-side modules applied when creating a sandbox. Each module lives in its own directory (`<id>/option.json` plus any co-located `Dockerfile`, `install` script, or seed files). Only use modules you trust: they can run sandbox commands, grant network or filesystem access, and start programs on the host (`host_mcp`).

## Discovery

The planner discovers and validates modules in this order (duplicate IDs or invalid fields fail discovery):

1. `scripts/creation_options/` — built-in modules.
2. `company/options/` — optional organization overlay (if present).
3. `local/options/` — gitignored local user modules (if present).
4. `--option-dir PATH` — repeatable on `sandbox create`, `sandbox restore` and `sandbox upgrade`.

For files executed in an image, set permissions explicitly in the Dockerfile, for example `COPY --chmod=0755 script /usr/local/bin/script`. Windows filesystems may not represent Linux executable permissions reliably.

## Schema reference

| Field | Purpose |
| --- | --- |
| `id` | Required unique identifier (lowercase letters, digits, hyphens; starts with a letter). |
| `label`, `help` | Required checklist display text. |
| `default` | Optional boolean (default `false`); when `true`, the option is pre-selected in the checklist. |
| `order` | Optional integer for checklist sort order (ordered first, then alphabetical by `id`). |
| `group` | The checklist groups all options with the same heading together, regardless of their original order. |
| `depends` | Optional array of option IDs that resolve and install first (cycles fail planning). |
| `env` | Optional map of workload environment variables. Planning fails if selected modules assign different values to the same variable. |
| `forward_ports` | Optional array of TCP ports (1–65535) to forward to host loopback. A `serve` port is included automatically. |
| `serve` | Optional background server for `sandbox serve [--name NAME] ID`: `{"command": [argv...], "port": PORT}`; `port` (`1`–`65535`) is auto-forwarded over loopback on `create` and `start`. The command runs detached as the sandbox user in `/sandbox` with the workload environment; `{local_port}` in an argument becomes the host-side forwarded port. Set `"wait_for_pairing": true` in `serve` to wait up to 20 seconds for a pairing URL even if the server already announced its listening address. A started server restarts whenever its sandbox starts until `sandbox serve ID --stop`. |
| `host_mcp` | Optional map of MCP servers that run on the host, outside the sandbox: `{"NAME": {"command": [argv...], "tools": [names...], "env": {...}}}`. Names must be unique across selected modules. `upgrade policy` applies changes. See [`host_mcp`](#host_mcp) below. |
| `seed_files` | Optional array of user-owned default files (co-located `source`, `target` supporting `$VAR`/`${VAR:-default}`/`~/`, and `mode`). |
| `install` | Optional shell installer run during setup with `/bin/sh -eu` as the sandbox user. Supply a positive integer `timeout` in seconds and optionally a `command` (string or array of lines). Omit `command` to run the co-located `install` file. Other keys are rejected. |
| `policy` | Optional OpenShell `network_policies` and `filesystem_policy` merged onto the [development baseline](../policy/public-packages.json) and linted with `openshell policy lint`. A `network_policies` rule may omit `endpoints` and supply only `{"binaries": [...]}` to append binaries to an existing rule. |

### `seed_files` modes

- `"create-if-missing"`: writes atomically (`0600`) only when `target` does not exist. Supports `skip_if_exists` for sibling files (e.g., `opencode.jsonc`).
- `"json-merge"`: deep `setdefault` merge of a JSON object into `target`, preserving existing user values.

### `host_mcp`

Each entry runs on the host (on Windows when using `sandbox.ps1`, otherwise beside the launcher) with the host user's environment plus any `env` keys—do not put secrets in `env`, since the saved plan keeps a copy. Pin versions of downloaded servers. `tools` lists allowed tool names (or `["*"]` for all, including future additions); only tools are relayed (no resources, prompts, sampling, or elicitation).

Inside the sandbox, configure agents to run `sandbox-mcp NAME` as a local (stdio) MCP server (`sandbox-mcp` lists available servers). Each agent connection starts its own host process, which exits when the client disconnects or on `sandbox stop`. Inspect calls, refusals, and server stderr on the host with `sandbox logs --mcp` (stored privately in the sandbox's host state, ~10 MB cap). See [security trade-offs](security.md#trade-offs-and-shared-responsibilities) before allowing write, shell, file, or arbitrary-URL tools.

## Example

Save `local/options/example-note/option.json`:

```json
{
  "id": "example-note",
  "label": "Add a workspace note",
  "help": "Create a small sandbox-local note.",
  "install": {
    "command": "mkdir -p /sandbox/notes && { test -e /sandbox/notes/example.txt || printf 'Hello\\n' > /sandbox/notes/example.txt; }",
    "timeout": 30
  }
}
```

Run `sandbox create option-demo` and select **Add a workspace note**, or skip the checklist with `sandbox create option-demo --options example-note`. A co-located `Dockerfile` (accepting `ARG WORKLOAD_IMAGE`) is built with `podman build` as an image layer. For a policy-only module example, see [Grant more access](../policy/README.md#grant-more-access); for full examples of `seed_files`, `install` files, image layers, and `policy`, see [scripts/creation_options/](../scripts/creation_options/).

## Creation plan and setup

Editing a module in the checkout leaves existing sandboxes and their next start unchanged. Use [policy upgrade](../policy/README.md) for eligible changes or [full upgrade](workspace-recovery.md#upgrade) for a new installation.

Setup runs once per new workspace in dependency order. If any installer fails, the whole attempt fails. Fix the cause and retry the original operation. Ordinary `sandbox start` starts services without replaying setup.

Restore and full upgrade populate the workspace before setup. Make installers idempotent so they skip existing installations, including user-updated versions. Prefer `seed_files` for defaults that must preserve user edits.
