#!/usr/bin/env bash
# Build "Chrono.app" and its .dmg (plus an old-name copy for Talio Time installs). Run on a Mac (or by .github/workflows/build-macos.yml).
#   bash packaging/macos/build.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
VERSION="${TALIO_VERSION:-$(python3 -c 'import talio_interface as t; print(t.__version__)')}"
ARCH="${TALIO_ARCH:-$(uname -m)}"
export TALIO_VERSION="$VERSION" TALIO_ARCH="$ARCH"

python3 -m venv .build-venv
.build-venv/bin/pip install --upgrade pip >/dev/null
.build-venv/bin/pip install -r requirements.txt pywebview pyinstaller

# App icon from the 1024px PNG, if present
if [ -f packaging/macos/icon.png ] && [ ! -f packaging/macos/TalioTime.icns ]; then
  ICONSET=$(mktemp -d)/TalioTime.iconset; mkdir -p "$ICONSET"
  for s in 16 32 128 256 512; do
    sips -z $s $s packaging/macos/icon.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    sips -z $((s*2)) $((s*2)) packaging/macos/icon.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o packaging/macos/TalioTime.icns   # file name kept: only the build uses it
fi

rm -rf build dist
.build-venv/bin/pyinstaller --noconfirm packaging/macos/talio_time.spec

sign() {   # sign a whole .app (Apple ID if set, else ad-hoc so macOS accepts every embedded library)
  if [ -n "${MACOS_SIGN_IDENTITY:-}" ]; then
    codesign --force --deep --options runtime --sign "$MACOS_SIGN_IDENTITY" "$1"
  else
    codesign --force --deep --sign - "$1"
  fi
  codesign --verify --deep --strict "$1" && echo "codesign OK: $1"
}
make_dmg() {   # make_dmg <app> <volume name> <dmg>
  local stage; stage=$(mktemp -d)
  cp -R "$1" "$stage/"
  ln -s /Applications "$stage/Applications"
  hdiutil create -volname "$2" -srcfolder "$stage" -ov -format UDZO "$3" >/dev/null
  if [ -n "${MACOS_SIGN_IDENTITY:-}" ] && [ -n "${APPLE_ID:-}" ]; then
    codesign --sign "$MACOS_SIGN_IDENTITY" "$3"
    xcrun notarytool submit "$3" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
          --password "$APPLE_APP_PASSWORD" --wait
    xcrun stapler staple "$3"
  fi
}

sign "dist/Chrono.app"
DMG="dist/Chrono-${VERSION}-macOS-${ARCH}.dmg"
make_dmg "dist/Chrono.app" "Chrono" "$DMG"

# The same app under the old name and layout, for computers still running Talio Time (before v1.6.0): their updater
# looks for TalioTime-<version>-macOS-<arch>.dmg with "Talio Time.app/Contents/MacOS/Talio Time" inside. After that
# update they run the new code, whose next update moves them to Chrono.app.
OLDAPP="dist/old/Talio Time.app"
rm -rf dist/old && mkdir -p dist/old
cp -R "dist/Chrono.app" "$OLDAPP"
mv "$OLDAPP/Contents/MacOS/Chrono" "$OLDAPP/Contents/MacOS/Talio Time"
/usr/libexec/PlistBuddy -c "Set :CFBundleExecutable Talio Time" "$OLDAPP/Contents/Info.plist"
sign "$OLDAPP"
make_dmg "$OLDAPP" "Chrono" "dist/TalioTime-${VERSION}-macOS-${ARCH}.dmg"
echo "Built $DMG"
