# Host sign-in for Azure and GitHub (`host-login`)

Uses the Azure CLI and GitHub CLI sign-ins on your computer, so you don't sign in again inside the sandbox. The sandbox only sees placeholders. The real tokens stay in its gateway, which adds them to requests for the matching service.

## Use

1. Install Azure CLI (`az`), GitHub CLI (`gh`) or both on the host and sign in to each. The host is Windows itself, or your own WSL 2 distro if you run `./sandbox` there.
2. Select the module in the `sandbox create` checklist.
3. Check it with `sandbox status`. `host-login=ready` means everything is connected. Otherwise the status names each service with a problem.

After signing in or fixing a problem on the host, run `sandbox start` to retry at once. Otherwise the launcher retries within 10 minutes.

If you had already signed in to `az` or `gh` inside the sandbox, that sign-in stays in use, and `sandbox status` says how to switch.

## What it connects

A service is connected only if the sandbox's other modules allow its hosts:

| Service in `sandbox status` | Used by |
| --- | --- |
| `github` | `gh`, and Git over HTTPS (GitHub Enterprise `GH_HOST`) |
| `azure` | `az`, Azure SDKs |
| `devops` | Git over HTTPS, `az repos`, NuGet restore |
| `devops-mcp` | Azure DevOps MCP server |
| `logs`, `insights` | KQL queries |
| `foundry`, `cognitive` | Model inference with Entra ID |

Not included: public GitHub, which is clone-only in the [baseline](../../../policy/README.md) and needs no sign-in, coding agents' own model sign-ins, and any other Azure service. Azure SDKs that ask for another service's token get an error.

## How it behaves

- **Renewal:** A background process on the host renews tokens while the sandbox runs, and ends with it. Running tools keep working when a token changes. After the computer sleeps, requests can fail for a short time until the renewal catches up.
- **Accounts:** A sandbox stays on the accounts it first connected with. If you switch accounts on the host, it keeps the old ones and `sandbox status` says so. To use the new account, run `sandbox upgrade`. A module's `ADO_TENANT_ID` selects the Entra tenant. Without it, the default tenant of the host's `az` is used.
- **Signing out:** `gh auth logout` on the host takes the GitHub token away from the sandbox within minutes. Entra tokens that were already issued work until they expire, usually after about an hour. `sandbox stop` ends both at once.
- **Policy:** The tokens follow the sandbox's live network policy. Removing a rule with `sandbox policy` or `sandbox upgrade policy` removes that access here too. If modules allow one service's hosts to different programs, that service is not connected and `sandbox status` names the rules.
- **Without the module:** If you upgrade and deselect it, run `gh auth login` and `az login` in the sandbox. Git and NuGet return to their normal sign-in by themselves.

See [Security](../../../docs/security.md#trade-offs-and-shared-responsibilities) for what sandbox code can do with these sign-ins.
