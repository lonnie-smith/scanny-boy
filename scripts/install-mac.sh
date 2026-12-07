#!/usr/bin/env bash
# Builds a Release ScannyBoy.app and installs it into /Applications.
#
#   ./scripts/install-mac.sh patch|minor|major
#
# The one required argument says which part of the version to increment. The
# new version is written to cli/pyproject.toml, cli/packaging/scanny_boy.spec
# and mac/project.yml before the build, so the app, its CLI helper and the
# toolbar label all agree. The app is always installed into /Applications, and
# any previously installed copy there is removed first. After a successful
# install the version bump is committed and tagged vX.Y.Z (only the version
# files and the lockfile are committed; other working-tree changes are left alone).
#
# Set SIGN_IDENTITY to re-sign the installed app with a stable identity (for
# example "Apple Development: Name (TEAMID)"). Ad-hoc signatures change on
# every rebuild, so macOS asks again for folder and camera permissions after
# each reinstall; a real identity keeps those grants.
#
# This is the local-install path only. There is no Developer ID signing or
# notarisation here (docs/ARCHITECTURE.md section 15).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST_DIR="/Applications"
# The ".noindex" suffix makes Spotlight skip the build products, so the only
# ScannyBoy.app it finds is the installed one.
BUILD_DIR="$ROOT_DIR/mac/build.noindex"
LEGACY_APP="$HOME/Applications/ScannyBoy.app"
BUILT_APP="$BUILD_DIR/Build/Products/Release/ScannyBoy.app"
DEST_APP="$DEST_DIR/ScannyBoy.app"

if [[ $# -ne 1 ]]; then
  echo "usage: $0 major|minor|patch" >&2
  exit 2
fi
BUMP="$1"

PYPROJECT="$ROOT_DIR/cli/pyproject.toml"
SPEC="$ROOT_DIR/cli/packaging/scanny_boy.spec"
PROJECT_YML="$ROOT_DIR/mac/project.yml"
LOCKFILE="$ROOT_DIR/cli/uv.lock"

CURRENT="$(sed -n 's/^version = "\([0-9]*\.[0-9]*\.[0-9]*\)"$/\1/p' "$PYPROJECT" | head -n 1)"
if [[ -z "$CURRENT" ]]; then
  echo "error: no x.y.z version found in $PYPROJECT" >&2
  exit 1
fi
IFS=. read -r MAJOR MINOR PATCH <<<"$CURRENT"
case "$BUMP" in
  major) MAJOR=$((MAJOR + 1)); MINOR=0; PATCH=0 ;;
  minor) MINOR=$((MINOR + 1)); PATCH=0 ;;
  patch) PATCH=$((PATCH + 1)) ;;
  *)
    echo "usage: $0 major|minor|patch" >&2
    exit 2
    ;;
esac
NEW_VERSION="$MAJOR.$MINOR.$PATCH"

TAG="v$NEW_VERSION"
if git -C "$ROOT_DIR" rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  echo "error: git tag $TAG already exists" >&2
  exit 1
fi

# A failed build must not leave the bumped version behind: restore the
# version files unless the release was recorded.
RELEASED=0
restore_versions() {
  if [[ "$RELEASED" -ne 1 ]]; then
    echo "Build failed; restoring version files to $CURRENT." >&2
    git -C "$ROOT_DIR" checkout -- "$PYPROJECT" "$SPEC" "$PROJECT_YML" "$LOCKFILE"
  fi
}
trap restore_versions EXIT

echo "Version: $CURRENT -> $NEW_VERSION"
sed -i '' "s/^version = \"$CURRENT\"$/version = \"$NEW_VERSION\"/" "$PYPROJECT"
sed -E -i '' "s/(\"CFBundle(Short)?Version(String)?\": )\"[0-9.]+\"/\1\"$NEW_VERSION\"/" "$SPEC"
sed -E -i '' "s/(CFBundle(Short)?Version(String)?: )\"[0-9.]+\"/\1\"$NEW_VERSION\"/" "$PROJECT_YML"

# uv.lock records the project's own version, and CI runs `uv sync --locked`,
# so the lockfile must move with it.
(cd "$ROOT_DIR/cli" && uv lock)

"$ROOT_DIR/scripts/build-cli.sh"

cd "$ROOT_DIR/mac"
xcodegen generate

xcodebuild build \
  -quiet \
  -scheme ScannyBoy \
  -configuration Release \
  -destination "platform=macOS,arch=$(uname -m)" \
  -derivedDataPath "$BUILD_DIR"

if [[ ! -d "$BUILT_APP" ]]; then
  echo "error: Release build did not produce $BUILT_APP" >&2
  exit 1
fi

# Sign the helper first, then the outer app, so the nested bundle's signature
# is never invalidated by signing the container.
if [[ -n "${SIGN_IDENTITY:-}" ]]; then
  echo "Re-signing with: $SIGN_IDENTITY"
  codesign --force --sign "$SIGN_IDENTITY" \
    "$BUILT_APP/Contents/Helpers/ScannyBoyCLI.app"
  codesign --force --sign "$SIGN_IDENTITY" "$BUILT_APP"
fi

echo
echo "Verifying the built app's signature:"
codesign --verify --deep --strict --verbose=1 "$BUILT_APP"

HELPER="$BUILT_APP/Contents/Helpers/ScannyBoyCLI.app/Contents/MacOS/scanny-boy"
if [[ ! -x "$HELPER" ]]; then
  echo "error: helper missing from the built app: $HELPER" >&2
  exit 1
fi

# Quit a running copy so the replacement is not swapped out from under it.
if pgrep -x ScannyBoy >/dev/null; then
  echo "ScannyBoy is running; asking it to quit."
  osascript -e 'tell application "ScannyBoy" to quit' || true
  for _ in {1..20}; do
    pgrep -x ScannyBoy >/dev/null || break
    sleep 0.5
  done
  if pgrep -x ScannyBoy >/dev/null; then
    echo "error: ScannyBoy did not quit; close it and rerun." >&2
    exit 1
  fi
fi

# Earlier versions of this script installed into ~/Applications; remove that
# copy so Spotlight and Launch Services do not see two installs.
if [[ -e "$LEGACY_APP" ]]; then
  echo "Removing legacy install: $LEGACY_APP"
  rm -rf "$LEGACY_APP"
fi

mkdir -p "$DEST_DIR"
# Remove the previously installed version so nothing from it survives.
if [[ -e "$DEST_APP" ]]; then
  echo "Removing previous install: $DEST_APP"
  rm -rf "$DEST_APP"
fi
# ditto keeps the bundle's signature, symlinks and extended attributes intact.
ditto "$BUILT_APP" "$DEST_APP"

codesign --verify --deep --strict "$DEST_APP"

echo
echo "Installed $DEST_APP"
echo "Launch it from Finder, Spotlight, or: open -a \"$DEST_APP\""

# Record the release: commit the version bump so the tag points at sources
# that actually carry this version, then tag it.
git -C "$ROOT_DIR" add -- "$PYPROJECT" "$SPEC" "$PROJECT_YML" "$LOCKFILE"
git -C "$ROOT_DIR" commit -m "Release $TAG" -- "$PYPROJECT" "$SPEC" "$PROJECT_YML" "$LOCKFILE"
RELEASED=1
git -C "$ROOT_DIR" tag -a "$TAG" -m "ScannyBoy $NEW_VERSION"
echo "Tagged $TAG (not pushed; run: git push origin $TAG)"
