# shellcheck shell=bash
smoke_test() {
    local installer
    installer=$(installer_command bun)
    workload "$name" /bin/sh -eu -c '
        binary=$(command -v bun)
        test "$binary" = "$HOME/.local/bin/bun"
        test "$(stat -Lc %u "$binary")" = "$(id -u)"
        version=$(bun --version)
        before=$(stat -Lc "%d:%i:%z" "$binary")
        /bin/sh -eu -c "$1"
        test "$(stat -Lc "%d:%i:%z" "$binary")" = "$before"
        test "$(bun --version)" = "$version"
        bun -e "if (6 * 7 !== 42) process.exit(1)"

        tmp=$(mktemp -d)
        trap "rm -rf \"$tmp\"" EXIT
        cd "$tmp"
        echo "{}" > package.json
        BUN_INSTALL_CACHE_DIR="$tmp/cache" bun add picocolors@1.1.1
        bun -e "import pc from \"picocolors\"; if (pc.createColors(false).red(\"ok\") !== \"ok\") process.exit(1)"
    ' sh "$installer"
}
