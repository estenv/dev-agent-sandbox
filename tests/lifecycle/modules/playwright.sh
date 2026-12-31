# shellcheck shell=bash
smoke_test() {
    workload "$name" node --input-type=module -e '
        for (const [method, url] of [
            ["GET", "https://storage.googleapis.com/unrelated-bucket/file.zip"],
            ["GET", "https://storage.googleapis.com/chrome-for-testing-public-other/file.zip"],
            ["POST", "https://storage.googleapis.com/chrome-for-testing-public/file.zip"],
            ["POST", "https://playwright.download.prss.microsoft.com/"],
            ["POST", "https://cdn.playwright.dev/builds/ffmpeg/1013/ffmpeg-linux.zip"],
        ]) {
            const response = await fetch(url, { method, signal: AbortSignal.timeout(15000) });
            if (response.status !== 403 || (await response.json()).error !== "policy_denied")
                throw Error(`Expected denial for ${method} ${url}`);
        }
    '
    workload "$name" /bin/sh -eu -c '
        cd "$(mktemp -d /sandbox/playwright-smoke.XXXXXX)"
        npm init -y >/dev/null
        npm install -D @playwright/test@1.66.0
        npx playwright install chromium firefox
        cat > playwright.config.js <<"JS"
module.exports = {
  projects: [
    { name: "chromium", use: { browserName: "chromium" } },
    { name: "firefox", use: { browserName: "firefox" } },
  ],
  webServer: { command: "node launcher.js", port: 54999 },
};
JS
        # Like pnpm, run the server in a process group of its own.
        cat > launcher.js <<"JS"
require("child_process").spawn(process.execPath, ["server.js"], { detached: true, stdio: "inherit" });
JS
        cat > server.js <<"JS"
require("http").createServer((request, response) => response.end()).listen(54999);
JS
        cat > headless.spec.js <<"JS"
const { test, expect } = require("@playwright/test");

test("renders and interacts with a page", async ({ page }) => {
    await page.setContent(`<button onclick="this.textContent=42">Compute</button>`);
    await page.getByRole("button").click();
    await expect(page.getByRole("button")).toHaveText("42");
});
JS
        timeout 120 npx playwright test --workers=1 --reporter=list
    '
}
