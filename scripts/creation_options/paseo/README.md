# Paseo (`paseo`)

Paseo browser and desktop UI for coding agents ([option.json](option.json), [config.json](config.json)). Install and sign in to your chosen agent separately.

1. On the host, run [`sandbox serve paseo`](../../../docs/tools.md#background-servers-sandbox-serve) and open the printed URL in a browser (no password needed).
2. Choose your agent and open a project under `/sandbox`. Paseo may use any enabled agent to generate workspace titles and commit messages; to pick one, open **Settings → Host → Workspaces → Manual**.

- **Update:** `npm install --global @getpaseo/cli@latest` in the sandbox, then `sandbox serve paseo --restart` on the host.

## Paseo Desktop on the host

**Disable the built-in daemon before connecting to the sandbox**—it runs agents and terminals on your host outside sandbox policy.

- **If Desktop has already started:** Open **Settings → local host → Daemon**, turn off **Manage built-in daemon**, and choose **Pause and stop** (if it says **Pause management**, Desktop attached to an existing daemon; check its PID before stopping it). Confirm status reads **not running**.
- **Before first launch:** With Desktop closed, create or merge into `desktop-settings.json` (`%APPDATA%\Paseo\`, `~/Library/Application Support/Paseo/`, or `${XDG_CONFIG_HOME:-~/.config}/Paseo/`):

  ```json
  { "version": 1, "settings": { "daemon": { "manageBuiltInDaemon": false } } }
  ```

- **Connect:** Run `sandbox serve paseo`, then in Desktop choose **Add host → Direct connection**, enter `127.0.0.1` and the printed **host port**, leave **Use SSL** off and password blank, and decline any prompt to **Enable built-in daemon**.
