# Security

Each sandbox runs in an unprivileged rootless Podman container behind a per-sandbox OpenShell gateway and egress supervisor (inside a dedicated Podman machine on Windows and macOS). Host folders, host credentials, peer sandboxes, and the Podman socket are not mounted; SSH agent and X11 forwarding are off; forwarded ports bind only to host loopback; only the host can change network policy.

## Common attack scenarios

- **Prompt injection stealing code or secrets:** Untrusted text in a repo, issue, PR, or tool output tricks an agent into reading credentials or exfiltrating source code.
  *Mitigation:* Host files and credentials stay outside. Sandbox processes can read sandbox credentials, and the allowlist limits destinations, though [allowed URLs and services can still carry data](#where-data-can-leave).
- **Malicious dependencies or install scripts:** A compromised package runs code during `npm install`, `pip`, `dotnet`, or a build to harvest tokens, fetch a second stage, or publish backdoored packages.
  *Mitigation:* The [baseline policy](../policy/README.md) blocks unlisted hosts, public package publishing, and pushes to public GitHub.
- **Destructive mistakes and runaway commands:** An agent deletes the wrong directory or breaks host tooling.
  *Mitigation:* Writes stay inside `/sandbox` and container temp directories; your host home, other repos, and other sandboxes are untouched.
- **Probing the host, local services, or internal network:** Code tries to reach local databases, the Podman socket, cloud metadata, or intranet services over VPN.
  *Mitigation:* No direct network route, no Podman socket, and no access to host loopback, local subnets, or unlisted internal hosts.
- **Persisting in shell or tooling:** A payload tampers with dotfiles, `PATH` tools, Git hooks, or agent instructions.
  *Mitigation:* Changes persist in `/sandbox`. By default, `sandbox remove` retains the workspace. Use `sandbox remove --delete-workspace` to permanently delete it.
- **Abusing host browser sessions:** A script tries to open a phishing page or hijack OAuth in your signed-in host browser.
  *Mitigation:* Browser handoff asks for explicit approval in a host prompt showing the URL and defaulting to **No** (disabled on native Linux). Approve only sign-ins you initiated.
- **Misusing granted services (not blocked by the sandbox):** Prompt injection or a mistake uses sandbox logins to push bad code, alter CI, or edit issues on an allowed service.
  *Mitigation:* The sandbox cannot distinguish intended from injected actions on allowed services—rely on branch protection, code review, secret scoping, and runner restrictions.

## Network access

- **Baseline and modules:** The [network policy](../policy/README.md) allows standard package downloads, npm bulk advisory checks, public GitHub cloning, and Copilot CLI releases. [Optional modules](tools.md#optional-modules) and overlays (`company/options/`, `local/options/`) add scoped routes for additional tools or organization services.
- **Azure data exposure:** With [Azure CLI](../scripts/creation_options/azure-cli/README.md), any sandbox process can query resource inventory and telemetry with the signed-in identity. Logs and resource tags can contain credentials even when direct secret retrieval is blocked—scope the identity's permissions accordingly.

### Where data can leave

Data inside the sandbox can still reach permitted destinations:

- **Model provider:** Prompts and code sent to your configured provider (e.g., GitHub Copilot).
- **Granted services:** Repos, issues, PRs, CI runners, and webhooks on allowed services.
- **Browser sign-in:** Any URL you approve in the host prompt.
- **Read-only vendor endpoints:** Request URLs reach allowed endpoints, and some opt-in proxies (e.g., Go module proxy) fetch upstream targets on your behalf.

## Trade-offs and shared responsibilities

- **No in-sandbox permission prompts:** Agents run autonomously behind the outer boundary and network policy.
- **Sandbox credentials:** GNOME Keyring stays unlocked while the sandbox runs, so any sandbox process can use stored credentials—prefer short-lived, scoped tokens. The keyring stays encrypted in [backups](workspace-recovery.md#backup) (its unlock key stays on the host), but **the `.tar.gz` archive itself is unencrypted** (source code and `.env` files are plaintext).
- **Host sign-ins:** With [host sign-in](../scripts/creation_options/host-login/README.md), tokens stay in the gateway behind placeholders so sandbox code cannot copy them out, but any sandbox process can *use* them for everything the live policy and your account allow while the sandbox runs. Omit it from sandboxes for untrusted code.
- **MCP servers on the host:** Modules using [`host_mcp`](creation-options.md#host_mcp) run servers outside the sandbox with your account and outside network policy. Any sandbox process can call every allowed tool with any arguments—allow only the tools you need (prefer read-only; avoid shell, file, or arbitrary-URL tools) and omit such modules from untrusted sandboxes.
- **Host integrations trust sandbox output:** VS Code Remote - SSH, Zed, companion desktop apps, your host terminal, and forwarded localhost ports consume sandbox output. Keep them updated, connect only what you use, and disconnect them if you suspect a compromise.
- **Uploads and persistence:** `sandbox upload` copies folders as-is (including `.env` files). Everything under `/sandbox` survives `sandbox upgrade` and backups, so upgrading does not clean a compromised workspace.
- **One sandbox by default:** To inspect untrusted code separately from your regular logins, create another sandbox without those overlay or sign-in modules.

## Recover a sandbox suspected of compromise

Neither [`sandbox upgrade`](workspace-recovery.md#upgrade) nor a post-compromise backup cleans `/sandbox`. Instead:

1. Run `sandbox autostart disable --name NAME`, then `sandbox stop NAME`, and disconnect host editors/desktop clients.
2. Revoke or rotate every token and session signed in inside that sandbox. Stopping already ends [host sign-ins](../scripts/creation_options/host-login/README.md) and [host MCP servers](creation-options.md#host_mcp); `sandbox logs --mcp` shows which host MCP tools were called.
3. Audit recent pushes, branches, PRs, and workflow changes on granted remote services.
4. Create a fresh sandbox and clone cleanly from remotes; do not copy old workspace files uninspected.
5. Delete the old workspace when done: `sandbox remove NAME --delete-workspace`.
