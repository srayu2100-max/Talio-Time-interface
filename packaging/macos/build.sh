#!/usr/bin/env bash
# Build "Talio Time.app" and a .dmg. Run on a Mac (or by .github/workflows/build-macos.yml).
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
  iconutil -c icns "$ICONSET" -o packaging/macos/TalioTime.icns
fi

rm -rf build dist
.build-venv/bin/pyinstaller --noconfirm packaging/macos/talio_time.spec

# Optional signing + notarisation (set these secrets to avoid the "unidentified developer" warning)
if [ -n "${MACOS_SIGN_IDENTITY:-}" ]; then
  codesign --force --deep --options runtime --sign "$MACOS_SIGN_IDENTITY" "dist/Talio Time.app"
else
  # No Apple ID: ad-hoc sign the whole bundle so macOS accepts every embedded library
  codesign --force --deep --sign - "dist/Talio Time.app"
fi
codesign --verify --deep --strict "dist/Talio Time.app" && echo "codesign OK"

DMG="dist/TalioTime-${VERSION}-macOS-${ARCH}.dmg"
STAGE=$(mktemp -d)
cp -R "dist/Talio Time.app" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "Talio Time" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null

if [ -n "${MACOS_SIGN_IDENTITY:-}" ] && [ -n "${APPLE_ID:-}" ]; then
  codesign --sign "$MACOS_SIGN_IDENTITY" "$DMG"
  xcrun notarytool submit "$DMG" --apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" \
        --password "$APPLE_APP_PASSWORD" --wait
  xcrun stapler staple "$DMG"
fi
echo "Built $DMG"
