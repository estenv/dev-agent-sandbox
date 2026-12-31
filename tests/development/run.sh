#!/bin/sh
set -eu

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

check_root_owned() {
    checked_path=$1
    while [ "$checked_path" != / ]; do
        [ "$(stat -c %u "$checked_path")" = 0 ] && [ ! -w "$checked_path" ] \
            || fail "Expected root ownership and read-only access for $checked_path"
        checked_path=$(dirname "$checked_path")
    done
}

check_tool() {
    tool_path=$(command -v "$1") || fail "Tool missing from PATH: $1"
    case "$tool_path" in
        /*) ;;
        *) fail "Expected an absolute tool path for $1, got $tool_path" ;;
    esac
    check_root_owned "$(dirname "$tool_path")"
    check_root_owned "$(readlink -f "$tool_path")"
}

check_version() {
    expected_version=$1
    shift
    actual_version=$("$@")
    [ "$actual_version" = "$expected_version" ] \
        || fail "Expected $* to report $expected_version, got $actual_version"
    printf '%s\n' "$actual_version"
}

[ "$(id -u)" = 10001 ] || fail "Expected sandbox UID 10001"
[ "$(pwd -P)" = /sandbox ] || fail "Run the fixture from /sandbox"
[ ! -S /var/run/podman.sock ] || fail "Podman socket visible in the workload"
[ ! -S /var/run/docker.sock ] || fail "Docker socket visible in the workload"
fixture_dir=$(CDPATH="" cd -- "$(dirname -- "$0")" && pwd -P)
for tool in node npm tsc python3 git cc make; do
    check_tool "$tool"
done
dotnet_host=$(readlink -f "$(command -v dotnet)")
[ "${DOTNET_ROOT:-}" = /sandbox/.local/share/dotnet ] && [ "$dotnet_host" = "$DOTNET_ROOT/dotnet" ] \
    || fail "Expected dotnet to resolve to the workspace DOTNET_ROOT"
for path in "$DOTNET_ROOT" "$dotnet_host" "$DOTNET_ROOT/sdk" "$DOTNET_ROOT"/sdk/*/dotnet.dll; do
    [ "$(stat -c %u "$path")" = "$(id -u)" ] && [ -w "$path" ] \
        || fail "Expected the sandbox developer to own and be able to write $path"
done
# uv is user-owned so `uv self update` works.
[ "$(command -v uv)" = /sandbox/.local/bin/uv ] && [ "$(stat -c %u /sandbox/.local/bin/uv)" = "$(id -u)" ] \
    || fail "Expected a user-owned uv in /sandbox/.local/bin"

work_dir=$(mktemp -d /sandbox/development-smoke.XXXXXX)
trap 'rm -rf -- "$work_dir"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cp -R "$fixture_dir/dotnet" "$fixture_dir/typescript" "$fixture_dir/python" "$work_dir"

export DOTNET_CLI_HOME="$work_dir/dotnet-home"
unset DOTNET_SKIP_WORKLOAD_INTEGRITY_CHECK
export DOTNET_CLI_TELEMETRY_OPTOUT=1
export DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=true
export DOTNET_NOLOGO=1
export npm_config_cache="$work_dir/npm-cache"
export npm_config_update_notifier=false
export UV_CACHE_DIR="$work_dir/uv-cache"
# Hermetic: this smoke test must use the bundled interpreter, never download one.
export UV_PYTHON_DOWNLOADS=never

(
    cd "$work_dir/dotnet"
    if ! dotnet restore tests/Tests.csproj --configfile NuGet.Config > "$work_dir/dotnet-restore.log" 2>&1; then
        cat "$work_dir/dotnet-restore.log"
        fail "Offline .NET restore failed"
    fi
    cat "$work_dir/dotnet-restore.log"
    if grep -Ei 'workload.*(integrity|repair)' "$work_dir/dotnet-restore.log"; then
        fail "Unexpected first-use .NET workload integrity warning"
    fi
    dotnet build -c Release --no-restore tests/Tests.csproj
    check_version dotnet-smoke dotnet app/bin/Release/net10.0/App.dll
    check_version dotnet-smoke app/bin/Release/net10.0/App
    dotnet tests/bin/Release/net10.0/Tests.dll
)

(
    cd "$work_dir/typescript"
    npm ci --offline --no-audit --no-fund --ignore-scripts
    npm run build
    check_version typescript-smoke node dist/main.js
    npm test
)

(
    cd "$work_dir/python"
    # The bundled interpreter is a system Python to uv, found via PATH.
    bundled_python=$(uv python find --offline --system 3.14)
    check_root_owned "$(readlink -f "$bundled_python")"
    uv sync --offline --locked --no-install-project --python "$bundled_python"
    # An upgrade can bring another patch release, so environments must not record the patch version.
    readlink .venv/bin/python | grep -F /cpython-3.14-linux-
    uv build --offline --python "$bundled_python" --wheel
    uv pip install --offline --no-deps dist/development_smoke-0.1.0-py3-none-any.whl
    check_version python-smoke .venv/bin/python -m development_smoke
    .venv/bin/python -m unittest discover -s tests -v
)

cd "$work_dir"
git init --quiet --initial-branch=main
cat > native.c <<'EOF'
#include <stdio.h>

int main(void)
{
    puts("native-smoke");
    return 0;
}
EOF
git add native.c
test "$(git diff --cached --name-only)" = native.c
# make must launch recipes under the sandbox's seccomp filter, both directly and via sh.
printf 'native: native.c\n\tcc -std=c17 -Wall -Wextra -Werror native.c -o $@\n\ttest -x $@ && true\n' > Makefile
make
check_version native-smoke ./native

printf 'Development toolchain smoke tests passed.\n'
