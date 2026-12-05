#!/usr/bin/env bash
# Audit a bdh-lock.txt against OSV with the pinned pip-audit:
#
#   builder/audit.sh <bdh-lock.txt> <app id> [mode] [context]
#
# mode: warn (default) or fail. context: pr (default), release, build or
# promote. Installs pip-audit from audit-requirements.txt (--require-hashes)
# into a throwaway venv, fetches the catalog's audit-exceptions.json unless
# BDH_AUDIT_EXCEPTIONS names a local file, and runs builder/audit.py.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
lock=$1
app=$2
mode=${3:-warn}
context=${4:-pr}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

python3 -m venv "$work/venv"
"$work/venv/bin/pip" install --quiet --disable-pip-version-check --require-hashes \
    -r "$here/audit-requirements.txt"

exceptions=${BDH_AUDIT_EXCEPTIONS:-}
if [ -z "$exceptions" ]; then
    exceptions="$work/audit-exceptions.json"
    url=${BDH_AUDIT_EXCEPTIONS_URL:-https://raw.githubusercontent.com/blackdiamondhub/bdh-app-catalog/main/audit-exceptions.json}
    code=$(curl -sS -o "$exceptions" -w '%{http_code}' "$url" || echo 000)
    case "$code" in
        200) ;;
        404) rm -f "$exceptions"; echo "audit: no audit-exceptions.json in the catalog yet" ;;
        *) echo "::warning title=Dependency audit::couldn't fetch audit-exceptions.json (HTTP $code); none honoured"
           rm -f "$exceptions" ;;
    esac
fi

"$work/venv/bin/python" "$here/audit.py" --lock "$lock" --app "$app" --mode "$mode" \
    --context "$context" --exceptions "$exceptions" --pip-audit "$work/venv/bin/python -m pip_audit" \
    ${BDH_AUDIT_JSON:+--json-out "$BDH_AUDIT_JSON"}
