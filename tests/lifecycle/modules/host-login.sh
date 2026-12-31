# shellcheck shell=bash
# A stand-in for the host's Azure CLI: its synthetic token is over OpenShell's 8192-byte limit for stored
# values. Its unreadable header makes Azure answer InvalidAuthenticationToken. The placeholder itself, or
# no token, gets AuthenticationFailed. So Azure's answer shows whether the token arrived, without an account.
login_dir=$(mktemp -d "$DEV_SB_STATE/host-login.XXXXXXXX")
cat > "$login_dir/az" <<'PY'
#!/usr/bin/env python3
import base64, json, time

def part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

expires = int(time.time()) + 3600
claims = {"tid": "11111111-2222-4333-8444-555555555555", "oid": "synthetic", "exp": expires, "pad": "x" * 8000}
print(json.dumps({"accessToken": f"synthetic.{part(claims)}.{'synthetic-host-token' * 2}", "expires_on": expires}))
PY
chmod +x "$login_dir/az"
export PATH="$login_dir:$PATH"

smoke_test() {
    local options="$repo/tests/lifecycle/host-login-options" azure answer
    login_state() { sandbox status "$name" | grep -q "host-login=$1"; }
    renewer_gone() { ! pgrep -f "_host-login $(sandbox_id "$name")" >/dev/null; }
    # Prints Azure's or OpenShell's error for the token that an Azure SDK would get.
    ask_azure() {
        workload_sh "$name" "$1" <<'SH'
            token=$(curl -sS --noproxy '*' -H "X-IDENTITY-HEADER: $IDENTITY_HEADER" \
                "$IDENTITY_ENDPOINT?api-version=2019-08-01&resource=https://management.azure.com" | jq -r .access_token)
            curl -sS --max-time 20 -H "Authorization: Bearer $token" "$1" | jq -r '.error | if type == "object" then .code else . end'
SH
    }
    azure='https://management.azure.com/subscriptions?api-version=2022-12-01'
    connected() { [[ $(ask_azure "$azure") == InvalidAuthenticationToken ]]; }

    # Nothing in the baseline uses a host sign-in.
    retry 20 login_state ready
    workload "$name" /bin/sh -c '! env | grep -q ^HOST_LOGIN_'

    # Setup must not run a program that the sandbox put first on its PATH.
    workload "$name" /bin/sh -c 'mkdir -p ~/.local/bin && printf "#!/bin/sh\necho []\n" > ~/.local/bin/python3 && chmod +x ~/.local/bin/python3'
    sandbox upgrade policy --name "$name" --no-defaults --option-dir "$options" --options host-login,host-login-grant
    retry 60 connected
    workload "$name" /bin/sh -c 'rm ~/.local/bin/python3'
    [[ $(ask_azure https://pypi.org/simple/pip/) == credential_endpoint_mismatch ]]
    # No synthetic token in sandbox process environments, arguments, /tmp or /sandbox, or on a host command line.
    workload_sh "$name" <<'SH'
        if cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline 2>/dev/null | tr '\0' '\n' | grep -q '[h]ost-tokensynthetic'; then exit 1; fi
        if grep -rqs '[h]ost-tokensynthetic' /tmp /sandbox; then exit 1; fi
        git config --global --get include.path | grep -Fxq /tmp/openshell-dev-sb-host-login/gitconfig
SH
    if pgrep -f '[h]ost-tokensynthetic' >/dev/null; then return 1; fi
    [[ -z $(podman ps -aq --filter "name=$(sandbox_id "$name")-mint") ]]

    sandbox stop "$name"
    retry 20 renewer_gone
    sandbox start "$name"
    retry 60 connected

    # Removing the rule must also remove the copy that comes with the token.
    sandbox policy update --name "$name" --remove-rule host_login_test
    answer=$(ask_azure "$azure" 2>&1 || true)
    [[ $answer != *InvalidAuthenticationToken* ]]
}
