#!/bin/sh
# Restore, build and run one pinned package per ecosystem through the sandbox's default network policy.
# run.sh covers the toolchains themselves and stays offline. Run this in a disposable sandbox.
set -eu
work_dir=$(mktemp -d /sandbox/packages.XXXXXX)
trap 'rm -rf -- "$work_dir"' EXIT
export NUGET_PACKAGES="$work_dir/nuget" npm_config_cache="$work_dir/npm-cache" UV_CACHE_DIR="$work_dir/uv-cache"

(
    mkdir "$work_dir/dotnet" && cd "$work_dir/dotnet"
    dotnet new console --no-restore
    dotnet add package Newtonsoft.Json --version 13.0.3
    echo 'System.Console.WriteLine(Newtonsoft.Json.JsonConvert.SerializeObject(new[] { "nuget" }));' > Program.cs
    [ "$(dotnet run)" = '["nuget"]' ]
)
(
    mkdir "$work_dir/dotnet-test" && cd "$work_dir/dotnet-test"
    dotnet new xunit
    dotnet test > test.log 2>&1 || { cat test.log; exit 1; }
    # dotnet test warns when it cannot create its private artifacts directory.
    if grep VSTEST_ARTIFACTS test.log; then exit 1; fi
)
(
    # A global tool must be on PATH, both by its own name and as a dotnet subcommand.
    dotnet tool install --global dotnet-ef --version 10.0.0
    dotnet-ef --version | grep -Fx 10.0.0
    dotnet ef --version | grep -Fx 10.0.0
    dotnet tool uninstall --global dotnet-ef
)
(
    mkdir "$work_dir/npm" && cd "$work_dir/npm"
    npm init --yes >/dev/null
    npm install --ignore-scripts --no-fund is-number@7.0.0
    node -e 'if (!require("is-number")("7")) process.exit(1)'
)
(
    mkdir "$work_dir/python" && cd "$work_dir/python"
    uv init --bare --name restore-check
    uv add six==1.17.0
    uv run python -c 'import six; assert six.__version__ == "1.17.0"'
)
printf 'Package restores passed.\n'
