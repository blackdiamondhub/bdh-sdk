#!/usr/bin/env bash
# Publish bdh-sdk $VERSION as the GitHub release $TAG, check what was
# published, and only then move the major tag ($MAJOR, e.g. v0).
#
# Safe to rerun: it finishes whatever an earlier run left undone. A tag with
# no release gets its release, a release missing an asset gets the asset, a
# draft gets published, and $MAJOR moves only once both assets download from
# the public release URL and verify. Apps reference
# app-ci.yml@v0, and the hub pins the release wheel URL, so v0 must never
# point at a version whose wheel isn't downloadable.
#
# Env: VERSION TAG MAJOR PRERELEASE (true|false), DIST (default dist; must
# hold the built wheel and sdist whenever an asset still has to be uploaded),
# SCRIPTS (where newest_stable.py is; default .github/scripts),
# GITHUB_REPOSITORY, DOWNLOAD_BASE (tests only; default the public
# https://github.com/<repo>/releases/download). Uses git (origin), gh and curl.
set -euo pipefail
: "${VERSION:?}" "${TAG:?}" "${MAJOR:?}" "${PRERELEASE:?}"
DIST=${DIST:-dist}
SCRIPTS=${SCRIPTS:-.github/scripts}
wheel_name="bdh_sdk-${VERSION}-py3-none-any.whl"
sdist_name="bdh_sdk-${VERSION}.tar.gz"

say() { echo "release: $*"; }
die() { echo "::error title=release::$*" >&2; exit 1; }

# 1. The version tag.
if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  say "tag $TAG exists"
else
  git tag -a "$TAG" -m "bdh-sdk $VERSION"
  git push origin "refs/tags/$TAG"
  say "tagged $TAG"
fi

# 2. The release and its two assets.
uploaded=()
if gh release view "$TAG" --json tagName >/dev/null 2>&1; then
  have=$(gh release view "$TAG" --json assets --jq '.assets[].name')
  missing=()
  for name in "$wheel_name" "$sdist_name"; do
    grep -qxF "$name" <<<"$have" || missing+=("$name")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    for name in "${missing[@]}"; do
      [ -f "$DIST/$name" ] || die "$TAG is missing $name and $DIST/$name wasn't built"
    done
    gh release upload "$TAG" "${missing[@]/#/$DIST/}"
    uploaded=("${missing[@]}")
    say "uploaded ${missing[*]} to the existing release $TAG"
  else
    say "release $TAG has both assets"
  fi
else
  for name in "$wheel_name" "$sdist_name"; do
    [ -f "$DIST/$name" ] || die "$DIST/$name wasn't built"
  done
  sha=$(sha256sum "$DIST/$wheel_name" | cut -d' ' -f1)
  {
    echo "bdh-sdk $VERSION"
    echo
    echo "Install:"
    echo
    echo '```'
    echo "pip install \"bdh-sdk @ git+https://github.com/${GITHUB_REPOSITORY}@${TAG}\""
    echo '```'
    echo
    echo "Wheel \`${wheel_name}\` sha256:"
    echo
    echo '```'
    echo "$sha"
    echo '```'
  } > "$DIST/release-notes.md"
  prerelease_flag=()
  [ "$PRERELEASE" = "true" ] && prerelease_flag=(--prerelease)
  gh release create "$TAG" "$DIST/$wheel_name" "$DIST/$sdist_name" \
    --title "bdh-sdk $VERSION" --notes-file "$DIST/release-notes.md" \
    --verify-tag "${prerelease_flag[@]}"
  uploaded=("$wheel_name" "$sdist_name")
  say "created release $TAG"
fi

# 3. Published, not a draft. gh release create makes a draft, uploads, then
# publishes; a run that died in between leaves a draft whose assets only an
# authenticated API call can see, so pip and the hub's pinned URL get a 404.
draft=$(gh release view "$TAG" --json isDraft --jq .isDraft)
if [ "$draft" = "true" ]; then
  gh release edit "$TAG" --draft=false || die "can't publish the draft release $TAG"
  say "published the draft release $TAG"
  draft=$(gh release view "$TAG" --json isDraft --jq .isDraft)
fi
[ "$draft" = "false" ] || die "$TAG is still a draft (isDraft=$draft)"

# 4. Verify what the world sees: both assets download from the public,
# unauthenticated release URL (the one the hub pins), the wheel is a valid
# zip for this version, the sdist a valid tarball, and anything this run
# uploaded is byte-for-byte what it built.
base=${DOWNLOAD_BASE:-https://github.com/${GITHUB_REPOSITORY}/releases/download}
check=$(mktemp -d)
trap 'rm -rf "$check"' EXIT
for name in "$wheel_name" "$sdist_name"; do
  curl -fsSL --retry 5 --retry-delay 3 --retry-all-errors -o "$check/$name" "$base/$TAG/$name" \
    || die "$base/$TAG/$name isn't publicly downloadable"
  [ -s "$check/$name" ] || die "$base/$TAG/$name is empty"
done
python3 - "$check/$wheel_name" "$VERSION" <<'PY' || die "$wheel_name on $TAG isn't a valid bdh-sdk $VERSION wheel"
import sys, zipfile
path, version = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(path) as z:
    assert z.testzip() is None
    meta = [n for n in z.namelist() if n.endswith(".dist-info/METADATA")]
    assert len(meta) == 1, meta
    assert f"\nVersion: {version}\n" in z.read(meta[0]).decode(), "version"
PY
tar -tzf "$check/$sdist_name" >/dev/null || die "$sdist_name on $TAG isn't a valid tarball"
for name in ${uploaded[@]+"${uploaded[@]}"}; do
  cmp -s "$DIST/$name" "$check/$name" || die "$name on $TAG differs from the one this run uploaded"
done
say "verified $wheel_name and $sdist_name at $base/$TAG"

# 5. Only now the major tag. Betas don't move it; an app opts in with
# sdk_ref: v<beta>. Nor does a maintenance release older than the newest
# stable one (0.63.1 after 0.64.0): it never moves backwards.
if [ "$PRERELEASE" = "true" ]; then
  say "$VERSION is a pre-release; leaving $MAJOR alone"
elif python3 "$SCRIPTS/newest_stable.py" "$VERSION" $(git tag -l "${MAJOR}.*"); then
  target=$(git rev-parse "$TAG^{commit}")
  current=$(git rev-parse -q --verify "refs/tags/$MAJOR^{commit}" || true)
  if [ "$current" = "$target" ]; then
    say "$MAJOR already at $TAG"
  else
    git tag -fa "$MAJOR" -m "bdh-sdk $VERSION" "$target"
    git push -f origin "refs/tags/$MAJOR"
    say "moved $MAJOR to $TAG"
  fi
else
  say "$VERSION is older than the newest stable ${MAJOR}.x; leaving $MAJOR alone"
fi
