#!/usr/bin/env bash
# Live Secret Service test; requires the normal launcher prerequisites and util-linux script.
# shellcheck source=tests/lifecycle/lib.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh" keyring

# Use a lightweight stock-equivalent image via DEV_SB_WORKLOAD_IMAGE so keyring stays
# enabled (unlike --image, which sets custom_image and disables keyring) without
# provisioning .NET or uv into /sandbox.
keyring_image=localhost/openshell-dev-sb-keyring:test
export DEV_SB_WORKLOAD_IMAGE=$keyring_image
inputs_tag=$(python3 -B -c '
import sys
sys.path.insert(0, sys.argv[1])
import gateway
print(gateway.inputs_tag())
' "$repo/scripts")
build_synthetic_image "$keyring_image" \
    "$repo/tests/lifecycle/synthetic/Dockerfile.keyring" "$repo/images/dev"
podman image tag "$keyring_image" "$inputs_tag"

collection=/sandbox/.local/share/openshell-dev-sb/keyring/keyrings/login.keyring
value=synthetic-secret-service-smoke-value
archive="$DEV_SB_STATE/workspace.tar.gz"
bus=unix:path=/tmp/openshell-dev-sb-keyring/bus

create keyring-source
key="$(state_dir keyring-source)/keyring-key"
sandbox keyring status --name keyring-source | grep -Fx 'keyring-source: keyring=ready'
[[ $(stat -c %a "$key") == 600 ]]
[[ $(remote keyring-source printenv DBUS_SESSION_BUS_ADDRESS) == "$bus" ]]
test ! -S "${bus#unix:path=}"
remote keyring-source test -S "${bus#unix:path=}"
remote keyring-source test ! -S /tmp/openshell-dev-sb-keyring/control
printf %s "$value" | remote keyring-source secret-tool store --label=Smoke key openshell-smoke
[[ $(remote keyring-source secret-tool lookup key openshell-smoke) == "$value" ]]
scan=0
remote keyring-source grep -raF -- "$value" /sandbox || scan=$?
[[ $scan == 1 ]]
printf 'secret-tool lookup key openshell-smoke; printf "\\n"\nexit\n' | terminal shell keyring-source |
    tr -d '\r' | grep -F "$value"

bus_id() {
    remote keyring-source gdbus call --session --dest org.freedesktop.DBus \
        --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.GetId
}
first_bus=$(bus_id)
sandbox start keyring-source
[[ $(bus_id) == "$first_bus" ]]
encrypted=$(remote keyring-source sha256sum "$collection")
sandbox stop keyring-source
sandbox backup --name keyring-source "$archive"
python3 - "$archive" "$value" <<'PY'
import gzip
import sys

secret = sys.argv[2].encode()
tail = b""
with gzip.open(sys.argv[1]) as archive:
    while chunk := archive.read(1024 * 1024):
        data = tail + chunk
        if secret in data:
            sys.exit("Synthetic secret found in the workspace archive.")
        tail = data[1 - len(secret):]
    if not archive.tell():
        sys.exit("Empty workspace archive.")
PY
sandbox start keyring-source
[[ $(bus_id) != "$first_bus" ]]
[[ $(remote keyring-source secret-tool lookup key openshell-smoke) == "$value" ]]

check_missing_secret() {
    local name=$1 sentinel="sentinel-$1" output status=0
    printf %s "$sentinel" | remote "$name" secret-tool store --label=Sentinel key sentinel
    output=$(remote "$name" secret-tool lookup key sentinel)
    [[ $output == "$sentinel" ]]
    output=$(remote "$name" secret-tool lookup key openshell-smoke 2>&1) || status=$?
    if [[ $status != 1 || -n $output ]]; then
        printf 'Expected a missing secret in %s (lookup exited %s).\n' "$name" "$status" >&2
        exit 1
    fi
}

create keyring-peer
sandbox keyring status --name keyring-peer | grep -Fx 'keyring-peer: keyring=ready'
check_missing_secret keyring-peer
sandbox restore --name keyring-copy "$archive" --no-defaults
sandbox keyring status --name keyring-copy | grep -Fx 'keyring-copy: keyring=ready'
[[ $(remote keyring-copy secret-tool lookup key openshell-smoke) == "$value" ]]
remove keyring-copy
mv "$key" "$DEV_SB_STATE/saved-key"
sandbox restore --name keyring-recovered "$archive" --no-defaults
mv "$DEV_SB_STATE/saved-key" "$key"
sandbox keyring status --name keyring-recovered | grep -Fx 'keyring-recovered: keyring=locked'
[[ $(remote keyring-recovered sha256sum "$collection") == "$encrypted" ]]
sandbox stop keyring-recovered
sandbox keyring reset --name keyring-recovered --confirm
sandbox keyring reset --name keyring-recovered --confirm
sandbox start keyring-recovered
sandbox keyring status --name keyring-recovered | grep -Fx 'keyring-recovered: keyring=ready'
check_missing_secret keyring-recovered
archived=$(remote keyring-recovered 'sha256sum /sandbox/.local/share/openshell-dev-sb/keyring.reset-*/keyrings/login.keyring')
[[ ${archived%% *} == "${encrypted%% *}" ]]
sandbox use keyring-peer
sandbox keyring reset --name keyring-recovered --confirm
sandbox keyring status --name keyring-recovered | grep -Fx 'keyring-recovered: keyring=ready'
[[ $(sandbox use) == keyring-peer ]]

sandbox stop keyring-source
mv "$key" "$DEV_SB_STATE/saved-key"
sandbox start keyring-source
sandbox keyring status --name keyring-source | grep -Fx 'keyring-source: keyring=locked'
[[ ! -e "$key" && $(remote keyring-source sha256sum "$collection") == "$encrypted" ]]
mv "$DEV_SB_STATE/saved-key" "$key"
sandbox remove keyring-source
[[ -f "$key" ]]
sandbox remove keyring-source --delete-workspace
[[ ! -e "$key" ]]
printf 'Keyring lifecycle smoke passed.\n'
