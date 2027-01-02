#!/usr/bin/env bash
set -euo pipefail

# Pinned verification tool versions shared by local development and CI.
RUFF_VERSION="0.17.8"
TY_VERSION="1.5.0"
SHELLCHECK_PY_VERSION="0.12.0.1"

fix=0
strict=0
if [[ -n "${CI:-}" ]]; then
    strict=1
fi

usage() {
    cat <<'EOF'
Usage: bash tests/verify.sh [--fix] [--strict]

Run the repository static verification checks (ruff, ty, shellcheck, and
PowerShell syntax checks) using pinned tool versions via uvx.

Options:
  --fix        Apply ruff auto-fixes and formatting before running remaining checks.
  --strict     Fail if pwsh is unavailable (enabled automatically when CI is set).
  -h, --help   Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --fix) fix=1 ;;
        --strict) strict=1 ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'verify.sh: unknown argument: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$repo"

if ! command -v uvx >/dev/null 2>&1; then
    printf 'verify.sh: uvx is required (install uv from https://docs.astral.sh/uv/).\n' >&2
    exit 1
fi

failed=()

run_step() {
    local label="$1"
    shift
    printf '\n==> %s\n' "$label"
    if ! "$@"; then
        failed+=("$label")
    fi
}

if [[ "$fix" -eq 1 ]]; then
    run_step "Ruff check --fix ($RUFF_VERSION)" \
        uvx "ruff==$RUFF_VERSION" check --fix --isolated --target-version py311 --ignore TRY004
    run_step "Ruff format ($RUFF_VERSION)" \
        uvx "ruff==$RUFF_VERSION" format --isolated --target-version py311
else
    run_step "Ruff check ($RUFF_VERSION)" \
        uvx "ruff==$RUFF_VERSION" check --isolated --target-version py311 --ignore TRY004
    run_step "Ruff format --check ($RUFF_VERSION)" \
        uvx "ruff==$RUFF_VERSION" format --check --isolated --target-version py311
fi

run_step "ty check ($TY_VERSION)" \
    uvx "ty==$TY_VERSION" check --python-version 3.11 --extra-search-path scripts

run_shellcheck() {
    local scripts=()
    local file first_line
    while IFS= read -r -d '' file; do
        case "$file" in
            *.sh | *.bash) scripts+=("$file") ;;
            *)
                first_line=""
                IFS= read -r first_line < "$file" || true
                if grep -Eq '^#!.*[/ ](ba|da)?sh([[:space:]]|$)' <<< "$first_line"; then
                    scripts+=("$file")
                fi
                ;;
        esac
    done < <(git ls-files -z -- sandbox scripts tests images company)

    if [[ ${#scripts[@]} -eq 0 ]]; then
        printf 'No shell scripts found.\n'
        return 0
    fi

    printf '%s\n' "${scripts[@]}"
    uvx --from "shellcheck-py==$SHELLCHECK_PY_VERSION" \
        shellcheck --severity=warning --external-sources "${scripts[@]}" || return
    # The host build adds the first line of these.
    uvx --from "shellcheck-py==$SHELLCHECK_PY_VERSION" shellcheck --shell=bash host/*.sh
}

run_step "ShellCheck ($SHELLCHECK_PY_VERSION)" run_shellcheck

run_pwsh_parse() {
    if ! command -v pwsh >/dev/null 2>&1; then
        if [[ "$strict" -eq 1 ]]; then
            printf 'verify.sh: pwsh is required in strict/CI mode.\n' >&2
            return 1
        fi
        printf 'Skipping PowerShell parse check (pwsh not installed).\n'
        return 0
    fi

    pwsh -NoProfile -Command '
        foreach ($file in (git ls-files "*.ps1")) {
            $errors = $null
            $null = [System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path $file).Path, [ref]$null, [ref]$errors)
            if ($errors) { $errors; exit 1 }
        }
    '
}

run_step "PowerShell parse check" run_pwsh_parse

if [[ ${#failed[@]} -gt 0 ]]; then
    printf '\nVerification failed:\n' >&2
    printf '  - %s\n' "${failed[@]}" >&2
    exit 1
fi

printf '\nAll verification checks passed.\n'
