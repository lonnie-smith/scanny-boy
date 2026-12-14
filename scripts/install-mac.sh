#!/usr/bin/env bash
# Builds a Release NegativeSpace.app and installs it into /Applications.
#
#   ./scripts/install-mac.sh
#
# Installs whatever version is currently in cli/pyproject.toml; it never bumps
# the version, commits or tags. The installed version is printed at the end.
# The app is always installed into /Applications, and any previously installed
# copy there is removed first.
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
# NegativeSpace.app it finds is the installed one.
BUILD_DIR="$ROOT_DIR/mac/build.noindex"
LEGACY_APP="$HOME/Applications/NegativeSpace.app"
# Installs made under the app's earlier name, Scanny Boy.
SCANNY_APPS=("$DEST_DIR/ScannyBoy.app" "$HOME/Applications/ScannyBoy.app")
BUILT_APP="$BUILD_DIR/Build/Products/Release/NegativeSpace.app"
DEST_APP="$DEST_DIR/NegativeSpace.app"

if [[ $# -ne 0 ]]; then
  echo "usage: $0" >&2
  exit 2
fi

PYPROJECT="$ROOT_DIR/cli/pyproject.toml"

VERSION="$(sed -n 's/^version = "\([0-9]*\.[0-9]*\.[0-9]*\)"$/\1/p' "$PYPROJECT" | head -n 1)"
if [[ -z "$VERSION" ]]; then
  echo "error: no x.y.z version found in $PYPROJECT" >&2
  exit 1
fi
echo "Version: $VERSION"

"$ROOT_DIR/scripts/build-cli.sh"

cd "$ROOT_DIR/mac"
xcodegen generate

xcodebuild build \
  -quiet \
  -scheme NegativeSpace \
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
    "$BUILT_APP/Contents/Helpers/NegativeSpaceCLI.app"
  codesign --force --sign "$SIGN_IDENTITY" "$BUILT_APP"
fi

echo
echo "Verifying the built app's signature:"
codesign --verify --deep --strict --verbose=1 "$BUILT_APP"

HELPER="$BUILT_APP/Contents/Helpers/NegativeSpaceCLI.app/Contents/MacOS/negative-space"
if [[ ! -x "$HELPER" ]]; then
  echo "error: helper missing from the built app: $HELPER" >&2
  exit 1
fi

# Quit a running copy so the replacement is not swapped out from under it.
if pgrep -x NegativeSpace >/dev/null; then
  echo "NegativeSpace is running; asking it to quit."
  osascript -e 'tell application "NegativeSpace" to quit' || true
  for _ in {1..20}; do
    pgrep -x NegativeSpace >/dev/null || break
    sleep 0.5
  done
  if pgrep -x NegativeSpace >/dev/null; then
    echo "error: NegativeSpace did not quit; close it and rerun." >&2
    exit 1
  fi
fi

# The app was renamed from Scanny Boy: quit and remove any copy under the old
# name so two apps do not share one library.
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
for old_app in "${SCANNY_APPS[@]}"; do
  if [[ -e "$old_app" ]]; then
    echo "Removing pre-rename install: $old_app"
    rm -rf "$old_app"
  fi
done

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
echo "Installed version: $VERSION"
