# Playwright (`playwright`)

Adds Ubuntu libraries and fonts for headless Chromium and Firefox plus download grants ([option.json](option.json)). Installs neither Playwright nor browsers so each project manages its own version.

```sh
npm install -D @playwright/test
npx playwright install chromium firefox   # omit --with-deps; or --only-shell chromium
```

- **Running tests:** Chromium and Firefox run with your project's own config. Keep the module's `--require` flag if you override `NODE_OPTIONS`. If parallel workers time out from memory pressure, raise the limit with `sandbox upgrade --memory GIB` or pass `--workers`. WebKit is not supported inside OpenShell—run WebKit tests on the host.
- **Updates:** `npm install -D @playwright/test@latest` and re-run `npx playwright install`.
- **Network access:** Allowed Node binaries can download browsers from Playwright and Chrome-for-Testing CDNs ([option.json](option.json)). Tests visiting external sites need separate [network grants](../../../policy/README.md).
