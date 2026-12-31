# shellcheck shell=bash
smoke_test() {
    local installer version
    version=$(pin go GO_VERSION)
    installer=$(installer_command go)
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" /bin/sh -eu -c '
        test "$(command -v go)" = "$HOME/.local/bin/go"
        go version | grep -Fq "go$1"
        tmp=$(mktemp -d /sandbox/go-smoke.XXXXXX)
        cd "$tmp" && go mod init example.com/smoke
        go mod download golang.org/x/text@v0.21.0
        # Toolchain switching (the update path) downloads through the proxy and checksum DB.
        GOTOOLCHAIN=go$2 go version | grep -Fq "go$2"
        cd / && rm -rf -- "$tmp"
    ' sh "$version" 1.27.4 # must be below the pin
}
