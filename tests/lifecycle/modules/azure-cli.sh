# shellcheck shell=bash
smoke_test() {
    local installer cli devops older_cli older_devops
    cli=$(pin azure-cli AZURE_CLI_VERSION) devops=$(pin azure-cli AZURE_DEVOPS_VERSION)
    # Update paths start from these; they must be below the pins.
    older_cli=2.94.0 older_devops=1.0.11
    workload "$name" /bin/sh -eu -c '
        test "$(command -v az)" = "$HOME/.local/bin/az"
        az version --output json | jq -e --arg cli "$1" --arg devops "$2" ".\"azure-cli\" == \$cli and .extensions.\"azure-devops\" == \$devops" >/dev/null
        az extension show --name azure-devops --query version --output tsv | grep -Fx "$2"
        az repos --help >/dev/null
        "$(uv tool dir)/azure-cli/bin/python" -m pip --version
        # The extension pulled its dependencies (e.g. distro) through normal pip resolution.
        test -d "$HOME/.azure/cliextensions/azure-devops/distro"
        profile="$HOME/.azure/azureProfile.json"
        if [ -e "$profile" ]; then
            jq -se "length == 1 and (.[0] | type == \"object\" and
                (.subscriptions // []) == [] and
                all(.. | objects; has(\"user\") or has(\"account\") | not))" "$profile" >/dev/null || {
                echo "Invalid Azure profile or unexpected signed-in account" >&2
                exit 1
            }
        fi
        az devops configure --defaults organization=https://dev.azure.com/example-org project=Example
    ' sh "$cli" "$devops"
    installer=$(installer_command azure-cli)
    # Retry keeps user defaults; then recovers a missing extension.
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" /bin/sh -eu -c '
        az devops configure --list | grep -Fq example-org
        az extension remove --name azure-devops
    '
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" /bin/sh -eu -c '
        az extension show --name azure-devops --query version --output tsv | grep -Fx "$2"
        az devops configure --list | grep -Fq example-org
        # Update paths, starting from older pinned versions.
        uv tool install --force --python 3.14 --with pip azure-cli==$3
        az extension remove --name azure-devops
        az extension add --name azure-devops --version $4 --yes --only-show-errors
        version_at_least() {
            printf "%s\n" "$2" | grep -Eq "^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$"
            printf "%s\n%s\n" "$1" "$2" | sort -VC
        }
        # `az upgrade` (pip installer via the uv tool entry point) updates the CLI and extensions in place.
        az upgrade --yes --all --only-show-errors
        version_at_least "$1" "$(az version --query "\"azure-cli\"" --output tsv)"
        version_at_least "$2" "$(az extension show --name azure-devops --query version --output tsv)"
        "$(uv tool dir)/azure-cli/bin/python" -m pip --version
        # The uv alternative still works on the pip-upgraded environment.
        uv tool install --upgrade --python 3.14 --with pip azure-cli
        version_at_least "$1" "$(az version --query "\"azure-cli\"" --output tsv)"
        az extension remove --name azure-devops
        az extension add --name azure-devops --version $4 --yes --only-show-errors
        az extension update --name azure-devops --only-show-errors
        version_at_least "$2" "$(az extension show --name azure-devops --query version --output tsv)"
        az repos --help >/dev/null
        # Bicep is not preinstalled; the first build downloads the latest release on its own.
        test ! -e "$HOME/.azure/bin/bicep"
        tmp=$(mktemp -d)
        printf "param p int = 1\noutput o int = p\n" > "$tmp/main.bicep"
        az bicep build --file "$tmp/main.bicep" --stdout | jq -e ".outputs.o" >/dev/null
        test -x "$HOME/.azure/bin/bicep"
        latest=$(az bicep version | grep -Eo "[0-9]+\.[0-9]+\.[0-9]+" | head -n1)
        az bicep install --version v0.48.1
        az bicep version | grep -Fq 0.48.1
        az bicep upgrade
        az bicep version | grep -Fq "$latest"
        rm -rf "$tmp"
    ' sh "$cli" "$devops" "$older_cli" "$older_devops"
    # A retry after the user updated must not downgrade.
    local upgraded_cli
    upgraded_cli=$(workload "$name" az version --query '"azure-cli"' --output tsv)
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" az version --query '"azure-cli"' --output tsv | grep -Fx "$upgraded_cli"
    # After an upgrade removes the interpreter, a retry rebuilds the environment at the user's version.
    workload "$name" /bin/sh -eu -c 'ln -sfn /usr/local/lib/uv/python/removed/bin/python3 "$(uv tool dir)/azure-cli/bin/python"
        ! az version >/dev/null 2>&1'
    workload "$name" /bin/sh -eu -c "$installer"
    workload "$name" az version --query '"azure-cli"' --output tsv | grep -Fx "$upgraded_cli"
    workload_sh "$name" <<'SH'
        for extension in resource-graph application-insights log-analytics; do
            az extension add --name "$extension" --yes --only-show-errors
        done
        az monitor app-insights query --help >/dev/null
        az monitor log-analytics query --help >/dev/null
        az graph query --help >/dev/null

        # No credentials. Distinguish Azure's own errors from gateway denials.
        curl -fsS --max-time 20 https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration |
            jq -e '.token_endpoint | endswith("/oauth2/v2.0/token")' >/dev/null
        arm=https://management.azure.com
        id=11111111-2222-4333-8444-555555555555
        sub=/subscriptions/$id
        providers=$arm$sub/resourceGroups/example/providers
        vm=$providers/Microsoft.Compute/virtualMachines/example
        cosmos=$providers/Microsoft.DocumentDB/databaseAccounts/example
        app=https://api.applicationinsights.io/v1/apps/$id
        logs=https://api.loganalytics.io/v1/workspaces/$id
        graph=/providers/Microsoft.ResourceGraph/resources
        check_response() {
            expected=$1
            shift
            response=$(curl -sS --max-time 20 "$@")
            printf '%s\n' "$response" | jq -se --arg expected "$expected" '
                length == 1 and (.[0].error | if type == "object" then .code else . end) == $expected
            ' >/dev/null || { echo "Expected $expected, got $response" >&2; exit 1; }
        }
        check_response AuthenticationFailed "$arm/subscriptions?api-version=2022-12-01"
        check_response AuthenticationFailed "$arm/providers/Microsoft.Management/managementGroups?api-version=2020-05-01"
        check_response SubscriptionNotFound "$arm$sub/resourcegroups?api-version=2021-04-01"
        check_response AuthenticationFailed --json '{"query":"Resources | count"}' "$arm$graph?api-version=2024-04-01"
        check_response SubscriptionNotFound "$arm$sub/resources?api-version=2021-04-01"
        check_response SubscriptionNotFound "$arm$sub/providers/Microsoft.Insights/eventtypes/management/values?api-version=2015-04-01"
        check_response SubscriptionNotFound "$vm/providers/Microsoft.Insights/metrics?api-version=2018-01-01"
        check_response SubscriptionNotFound "$vm/providers/Microsoft.Insights/diagnosticSettings?api-version=2021-05-01-preview"
        site=$providers/Microsoft.Web/sites/example
        for read in "$arm$sub/providers/Microsoft.Web/sites" "$providers/Microsoft.Insights/components" \
            "$providers/microsoft.insights/components/example" "$cosmos" "$site/config/web" "$site/slots" \
            "$site/slots/example" "$providers/Microsoft.Resources/deployments/example" \
            "$providers/Microsoft.Web/sites/order-processes/config/web"; do
            check_response SubscriptionNotFound "$read?api-version=2015-05-01"
        done
        for zone in io azure.com; do
            check_response ApplicationNotFoundError --json '{"query":"requests | count"}' "https://api.applicationinsights.$zone/v1/apps/$id/query"
            check_response ApplicationNotFoundError "https://api.applicationinsights.$zone/v1/apps/$id/query?query=requests"
            check_response AuthorizationRequiredError --json '{"query":"AppRequests | count"}' "https://api.loganalytics.$zone/v1/workspaces/$id/query"
            check_response AuthorizationRequiredError "https://api.loganalytics.$zone/v1/workspaces/$id/query?query=AppRequests"
        done

        check_response policy_denied "$cosmos/readonlykeys?api-version=2025-10-15"
        for read in "$cosmos/readOnlyKeys" "$cosmos/readonlykeys/" "$providers/Microsoft.Network/connections/example/sharedKey" \
            "$providers/Microsoft.NotificationHubs/namespaces/example/authorizationRules/example" \
            "$site/functions/admin/token" "$site/hostruntime/admin/vfs/" \
            "$site/processes/1" "$site/slots/example/instances/example/processes/1/dump" "$cosmos/readonlykeys%20" \
            "$providers/Microsoft.Automation/automationAccounts/example/agentRegistrationInformation" \
            "$providers/Microsoft.Network/expressRouteCircuits/example/authorizations/example" \
            "$providers/Microsoft.Web/connections/example/extensions/proxy/secrets" \
            "$providers/Microsoft.AppConfiguration/configurationStores/example/keyValues/example"; do
            check_response policy_denied "$read?api-version=2021-04-01"
        done
        for query in "$providers/Microsoft.Network/networkInterfaces/example/effectiveRouteTable" \
            "$arm$sub/providers/Microsoft.PolicyInsights/policyStates/latest/queryResults"; do
            check_response SubscriptionNotFound -X POST -H 'Content-Length: 0' "$query?api-version=2024-10-01"
        done
        check_response policy_denied -X POST "$arm$sub/providers/Microsoft.PolicyInsights/policyStates/latest/triggerEvaluation?api-version=2024-10-01"
        check_response policy_denied -X POST "$site/config/appsettings/list?api-version=2023-12-01"
        check_response policy_denied -X POST "$site/publishxml?api-version=2023-12-01"
        check_response policy_denied -X POST "$providers/Microsoft.ServiceBus/namespaces/example/authorizationRules/example/listKeys?api-version=2021-11-01"
        check_response policy_denied -X POST "$cosmos/listConnectionStrings?api-version=2025-10-15"
        check_response policy_denied -X DELETE "$site?api-version=2023-12-01"
        check_response policy_denied -X POST "$app/events"
        check_response policy_denied -X POST "$logs/query/extra"
        check_response policy_denied -X PUT "$arm$sub/resourcegroups/example?api-version=2021-04-01"
        check_response policy_denied -X POST "$arm$sub/providers/Microsoft.Compute/register?api-version=2021-04-01"
        check_response policy_denied -X POST "$arm$graph/extra?api-version=2024-04-01"
SH
}
