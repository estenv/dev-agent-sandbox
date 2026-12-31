#!/usr/bin/env bash
# live.sh [light|core|modules [MODULE...]|keyring|upgrade|full]. Light by default.
set -euo pipefail
exec python3 "$(dirname -- "${BASH_SOURCE[0]}")/live.py" "$@"
