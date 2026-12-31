# OpenCode (`opencode`)

OpenCode CLI, restricted to GitHub Copilot ([option.json](option.json), [opencode.json](opencode.json)).

- **Sign-in:** `opencode auth login` → GitHub Copilot.
- **Serve:** [`sandbox serve opencode`](../../../docs/tools.md#background-servers-sandbox-serve) uses the fixed password `opencode` (user `opencode`) on host loopback. Sandbox terminals can share the server with `OPENCODE_PASSWORD=opencode opencode --server` and the in-sandbox URL.
- **Update:** `opencode upgrade` or `npm install -g --allow-scripts=@opencode/cli @opencode/cli@latest`.
- **Exceptions:** OpenCode has no switch to disable `webfetch`, so a permission rule denies arbitrary fetches. Its GitHub release-asset rule allows any repository because on-demand tree-sitter grammars span 30+ repositories.

## OpenCode Desktop on the host

Desktop runs outside sandbox policy. Download the matching [OpenCode release](https://github.com/anomalyco/opencode/releases) and verify `SHA256SUMS`.

1. On the host, run `sandbox serve opencode`.
2. In Desktop's **Add server** dialog, enter the printed host URL and password `opencode`, and select the sandbox server instead of starting a local one.

To use OpenCode from [T3 Code](../t3/README.md), select both `t3` and `opencode`.
