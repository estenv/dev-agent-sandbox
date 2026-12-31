#!/bin/sh
set -eu

dotnet_version=10.0.404
node_version=24.22.3
typescript_version=5.9.3
python_version=3.14.10
python_build=20261201
gh_version=2.106.1

# SHA-512 from the .NET release metadata and npm TypeScript dist.integrity.
# https://dotnetcli.blob.core.windows.net/dotnet/release-metadata/10.0/releases.json
# https://registry.npmjs.org/typescript/5.9.3
typescript_sha=8e5d6f6733c38a72ebf5e52ddc9feded5e8580d130f508ef04f772b33f4a7d00c3e357d0ac2d98e2f290762694a454f86d795bd511e12e9a7cc2d9ba3394e04b

# SHA-256 from the signed Node manifest and the Astral release metadata.
# https://nodejs.org/dist/v24.22.3/SHASUMS256.txt
# https://github.com/astral-sh/python-build-standalone/releases/tag/20261201
# https://github.com/cli/cli/releases/tag/v2.106.1
case "$1" in
    amd64)
        node_arch=x64
        astral_arch=x86_64
        dotnet_sha=577d0eb17fec33d029104c5c63a1ab0accc3e28776274abef2218dbac5af18d2109b5406d26b31d76f5c245215e3ba0926a94c20246c672c41847c9e1eb1dc50
        node_sha=4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb
        python_sha=5fb0ad8fb10728de5e0edc7d70b816263cbeed6760cea9d0bcd9846fd2039589
        gh_sha=1bbab1a7006c882dcfb729ea48dd592958b0a681b38da26692018f941955266d
        ;;
    arm64)
        node_arch=arm64
        astral_arch=aarch64
        dotnet_sha=3533a3869da219cac45c567aadac3d8e96cdf1c6a04fe1c1d5fdeefea5d45af8424488f0144730d11b4a751f7ad546fb11e4c2b2725cd8401efee726711f8f11
        node_sha=6e51a2ada00f0011cc266f65d98922b403d7ad88f809ca2aa615a5fe1ce6e86c
        python_sha=c621a9b25eeca6cd6f5d0d7c5b555c3a5d6035703986b0e14625cc181e83a34c
        gh_sha=b661012cb007e5bb27ddc95946c1a4280d266f93af0c99cae7623b7480b72024
        ;;
    *)
        printf 'Unsupported toolchain architecture: %s\n' "$1" >&2
        exit 1
        ;;
esac

download_dir=$(mktemp -d)
trap 'rm -rf "$download_dir"' EXIT

fetch() {
    curl --fail --silent --show-error --location --retry 3 \
        --connect-timeout 15 --speed-limit 1024 --speed-time 30 \
        --proto '=https' --proto-redir '=https' --output "$download_dir/$1" "$2"
    printf '%s  %s\n' "$3" "$download_dir/$1" | "$4" --check
}

dotnet_archive="dotnet-sdk-$dotnet_version-linux-$node_arch.tar.gz"
fetch "$dotnet_archive" "https://builds.dotnet.microsoft.com/dotnet/Sdk/$dotnet_version/$dotnet_archive" \
    "$dotnet_sha" sha512sum

node_archive="node-v$node_version-linux-$node_arch.tar.xz"
fetch "$node_archive" "https://nodejs.org/dist/v$node_version/$node_archive" "$node_sha" sha256sum

typescript_archive="typescript-$typescript_version.tgz"
fetch "$typescript_archive" "https://registry.npmjs.org/typescript/-/$typescript_archive" \
    "$typescript_sha" sha512sum

python_target="$astral_arch-unknown-linux-gnu"

python_archive="cpython-$python_version+$python_build-$python_target-install_only_stripped.tar.gz"
fetch "$python_archive" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/$python_build/cpython-$python_version%2B$python_build-$python_target-install_only_stripped.tar.gz" \
    "$python_sha" sha256sum

gh_release="gh_${gh_version}_linux_$1"
gh_archive="$gh_release.tar.gz"
fetch "$gh_archive" "https://github.com/cli/cli/releases/download/v$gh_version/$gh_archive" \
    "$gh_sha" sha256sum

toolchains=/usr/local/lib/openshell-dev-sb
python_store=/usr/local/lib/uv/python
install -d "$toolchains/dotnet-seed" "$toolchains/node" "$toolchains/typescript"
install -m 0444 "$download_dir/$dotnet_archive" "$toolchains/dotnet-seed/sdk.tar.gz"
printf '%s\n' "$dotnet_version" > "$toolchains/dotnet-seed/version"
tar -xJf "$download_dir/$node_archive" --no-same-owner --strip-components=1 -C "$toolchains/node"
# Keep global installs user-local.
printf '\n%s\n' 'prefix=${HOME}/.local' >> "$toolchains/node/lib/node_modules/npm/npmrc"
tar -xzf "$download_dir/$typescript_archive" --no-same-owner --strip-components=1 -C "$toolchains/typescript"
tar -xzf "/tmp/uv-release/uv-$python_target.tar.gz" --no-same-owner -C "$download_dir"
tar -xzf "$download_dir/$gh_archive" --no-same-owner -C "$download_dir" "$gh_release/bin/gh"

install -m 0755 "$download_dir/$gh_release/bin/gh" /usr/local/bin/gh

# Let uv apply its managed interpreter layout and relocate native build metadata.
# Use the verified local archive as its only source. This build-time uv is not shipped;
# the sandbox user gets their own at creation (install-uv).
python_mirror="$download_dir/python-mirror"
install -d "$python_mirror/$python_build"
mv "$download_dir/$python_archive" "$python_mirror/$python_build/"
UV_PYTHON_CPYTHON_BUILD="$python_build" "$download_dir/uv-$python_target/uv" --no-config --cache-dir "$download_dir/uv-cache" \
    python install --offline --no-bin --install-dir "$python_store" --mirror "file://$python_mirror" "$python_version"
chmod -R go-w "$toolchains" "$python_store"

ln -s /sandbox/.local/share/dotnet/dotnet /usr/local/bin/dotnet
ln -s "$toolchains/node/bin/node" "$toolchains/node/bin/npm" "$toolchains/node/bin/npx" /usr/local/bin/
ln -s "$toolchains/typescript/bin/tsc" "$toolchains/typescript/bin/tsserver" /usr/local/bin/
# uv environments in the workspace record this path. Use uv's minor-version link so they
# keep working when an upgrade brings another patch release.
ln -s "$python_store/cpython-${python_version%.*}-linux-$astral_arch-gnu/bin/python3" /usr/local/bin/python3
# Environments from the first shared images recorded the 3.14.10 path instead.
legacy_python="$python_store/cpython-3.14.10-linux-$astral_arch-gnu"
[ -e "$legacy_python" ] || ln -s "cpython-3.14-linux-$astral_arch-gnu" "$legacy_python"
ln -s python3 /usr/local/bin/python
