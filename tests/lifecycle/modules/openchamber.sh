# shellcheck shell=bash
smoke_test() {
    workload "$name" /bin/sh -eu -c '
        openchamber --version
        test -w "$HOME/.local/bin/openchamber"
        test "$OPENCODE_BINARY" = "$(command -v opencode)"
        test "$DO_NOT_TRACK" = 1
        settings=$HOME/.config/openchamber/settings.json
        test -w "$settings"
        node -e "process.exit(require(process.argv[1]).reportUsage === false ? 0 : 1)" "$settings"
    '
    workload "$name" node --input-type=module -e '
        const request = (path, options) => fetch("https://api.openchamber.dev/v1/" + path, {
            signal: AbortSignal.timeout(15000), ...options
        });
        const notes = await request("changelog/full");
        if (!notes.ok) throw Error("Changelog HTTP " + notes.status);
        const update = await request("update/check", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({
                appType: "web", platform: "linux", arch: process.arch, channel: "stable",
                currentVersion: process.argv[1], reportUsage: false
            })
        });
        if (!update.ok) throw Error("Update check HTTP " + update.status);
        for (const [method, path] of [
            ["GET", "update/check"], ["POST", "changelog/full"], ["POST", "push/send"]
        ]) {
            const res = await request(path, {method});
            if (res.status !== 403 || (await res.json()).error !== "policy_denied")
                throw Error("Expected policy denial for " + method + " " + path);
        }
    ' "$(workload "$name" openchamber --version | grep -Eo '[0-9]+[.][0-9]+[.][0-9]+' | head -1)"
    check_serve "$name" openchamber "$(serve_port openchamber)" '127[.]0[.]0[.]1'
}
