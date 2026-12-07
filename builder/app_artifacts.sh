#!/usr/bin/env bash
# Everything an app release publishes besides the wheel itself, checked by
# building and smoke-testing the image the platform will build from it:
#
#   builder/app_artifacts.sh <wheel> <pyproject.toml> <out dir> [base image]
#
# Writes to <out dir>: the wheel, bdh-app.json (build config + manifest),
# bdh-lock.txt, bdh-extra.Dockerfile (custom_base apps only, copied from
# docker/bdh-extra.Dockerfile next to pyproject.toml) and smoke.json, and
# leaves the image tagged bdh-app-<id>:candidate. The base defaults to the
# runtime of the app version's channel, as the catalog builder picks it: a
# final version builds on ghcr.io/blackdiamondhub/bdh-app-runtime:hub-api-${HUB_API:-2}
# (always a final bdh-sdk), a PEP 440 pre-release (a beta) on hub-api-<N>-beta
# (falling back to hub-api-<N> while that tag doesn't exist). Set
# BDH_RUNTIME_CHANNEL=stable|beta to choose. The base is pulled and pinned by
# digest, and written to <out dir>/base.txt. SMOKE_ENV_FILE / SMOKE_SETTLE are
# passed to smoke.sh.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
wheel=$1
pyproject=$2
out=$3
base=${4:-}

if [ -z "$base" ]; then
    stable=ghcr.io/blackdiamondhub/bdh-app-runtime:hub-api-${HUB_API:-2}
    channel=${BDH_RUNTIME_CHANNEL:-auto}
    if [ "$channel" = auto ]; then
        channel=$(python3 - "$pyproject" <<'PY'
import re, sys, tomllib
version = tomllib.load(open(sys.argv[1], "rb"))["project"]["version"]
try:
    from packaging.version import Version
    beta = Version(version).is_prerelease
except ImportError:
    beta = re.search(r"(a|b|rc)\d+$", version) is not None
except Exception:
    beta = False
print("beta" if beta else "stable")
PY
)
    fi
    case "$channel" in
        stable) base=$stable ;;
        beta)
            base=$stable-beta
            if [ "${BDH_ALLOW_UNPINNED_BASE:-}" != 1 ] && ! docker pull -q "$base" >/dev/null 2>&1; then
                echo "warning: $base not found; using $stable" >&2
                base=$stable
            fi
            ;;
        *) echo "BDH_RUNTIME_CHANNEL must be stable or beta, not $channel" >&2; exit 2 ;;
    esac
    echo "runtime channel: $channel"
fi

case "$base" in
    *@sha256:*) ;;
    *)
        if [ "${BDH_ALLOW_UNPINNED_BASE:-}" != 1 ]; then
            docker pull -q "$base" >/dev/null
            base=$(docker image inspect -f '{{index .RepoDigests 0}}' "$base")
        fi
        ;;
esac
echo "base: $base"
# Tests: stop once the base is chosen.
[ "${BDH_BASE_ONLY:-}" != 1 ] || exit 0

mkdir -p "$out"
echo "$base" > "$out/base.txt"
cp "$wheel" "$out/"
python3 "$here/bdh_build.py" config --pyproject "$pyproject" --wheel "$wheel" -o "$out/bdh-app.json"
extra="$(dirname "$pyproject")/docker/bdh-extra.Dockerfile"
[ ! -f "$extra" ] || cp "$extra" "$out/bdh-extra.Dockerfile"
bash "$here/lock.sh" "$base" "$out"
app=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["id"])' "$out/bdh-app.json")
BDH_ALLOW_UNPINNED_BASE=1 bash "$here/build_app.sh" "$out" "$base" "bdh-app-$app:candidate"
bash "$here/smoke.sh" "bdh-app-$app:candidate" "$out/smoke.json"
