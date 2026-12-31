# Network policy

Every new sandbox starts with the [development network baseline](public-packages.json); unlisted outbound access is denied.

Selected [creation options](../docs/tools.md#optional-modules) append their own scoped rules; see each module's README and `option.json`.

## Grant more access

A sandbox's persistent policy comes from its modules. Put grants in a module and apply them with `sandbox upgrade policy`:

1. Find the denied request with `sandbox logs --denied` (run commands on the **host**). Path and method denials name the rule (`policy:NAME`); connection denials name the binary.
2. Add the rule to a module's `policy` fragment, for example a new policy-only module `local/options/my-grants/option.json` with `id`, `label`, `help`, and `policy` ([schema and discovery](../docs/creation-options.md)):

   ```json
   {
     "id": "my-grants",
     "label": "My grants",
     "help": "Extra egress for my tools.",
     "policy": {
       "network_policies": {
         "example_read": {
           "endpoints": [
             { "host": "example.com", "port": 443, "protocol": "rest", "enforcement": "enforce", "access": "read-only" }
           ],
           "binaries": [{ "path": "/usr/bin/curl" }]
         }
       }
     }
   }
   ```
3. Run `sandbox upgrade policy` and select the module in the checklist, which starts from the current selection.

Listing `binaries` is for attribution and clearer denial logs, not an enforcement boundary: any script run by an allowed interpreter (`node`, `dotnet`, `python`) or a binary placed at a user-writable bound path receives that grant. Judge each rule's hosts, paths and methods as if every process in the sandbox could use them.

`sandbox upgrade policy` recomputes policy from current module definitions and applies it to the gateway, starting a stopped sandbox first. Use `--dry-run` to preview changes to a running sandbox. Network grants, loopback ports and [host MCP servers](../docs/creation-options.md#host_mcp) change in place. Filesystem changes, including removed access, take effect only after `sandbox stop` and `sandbox start`. If adding or removing a module or one of its dependencies would change installers, image layers, seeded files, environment settings or background servers (`serve`), use [a full upgrade](../docs/workspace-recovery.md#upgrade). Updates to those parts of modules you already have also wait for a full upgrade.

Without the checklist, `--options my-grants` adds to the current selection. Use the interactive checklist to deselect modules.

## Inspect or change the gateway directly

For diagnosis or a temporary grant, edit the live policy:

```sh
umask 077
sandbox policy get --base > reviewed-policy.json
sandbox policy lint reviewed-policy.json && sandbox policy set reviewed-policy.json
sandbox policy update --remove-rule RULE_NAME
```

Such changes apply only to that sandbox's gateway. `sandbox upgrade` and `sandbox upgrade policy` reset them to the selected modules' policy. Both report detected changes and ask before discarding them (scripted: `--discard-policy-changes`), but detection does not cover every change within an existing rule. Keep persistent changes in a module rather than relying on this prompt. `sandbox policy list` shows revisions, and `sandbox policy get` without `--base` shows the effective policy ([OpenShell policy docs](https://docs.nvidia.com/openshell/v0.1.12/how-it-works/policies/manage-policies)).
