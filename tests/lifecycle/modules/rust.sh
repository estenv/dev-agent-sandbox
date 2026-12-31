# shellcheck shell=bash
smoke_test() {
    local installer
    # The installer is safe to retry.
    installer=$(installer_command rust)
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" /bin/sh -eu -c '
        test "$(command -v cargo)" = "$HOME/.cargo/bin/cargo"
        tmp=$(mktemp -d /sandbox/rust-smoke.XXXXXX)
        cd "$tmp" && cargo new --quiet smoke && cd smoke
        cargo add --quiet itoa@1
        cargo build --quiet
        rustup update
        cd / && rm -rf -- "$tmp"
    '
}
