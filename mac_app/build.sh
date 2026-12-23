#!/bin/sh
# Builds mac_app/build/Pi-Cockpit.app with the Command Line Tools (no Xcode):
#   sh mac_app/build.sh
# Install: copy the app to /Applications (or ~/Applications) and drag it into the Dock.
set -eu

HERE="$(cd "$(dirname "$0")" && pwd)"
BUILD="$HERE/build"
APP="$BUILD/Pi-Cockpit.app"

rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

echo "Compiling ..."
swiftc -O -swift-version 5 -target "$(uname -m)-apple-macos12.0" \
    -o "$APP/Contents/MacOS/PiCockpit" "$HERE/PiCockpit.swift"
cp "$HERE/Info.plist" "$APP/Contents/Info.plist"

echo "Drawing the icon ..."
ICONSET="$BUILD/AppIcon.iconset"
rm -rf "$ICONSET"
mkdir -p "$ICONSET"
swift "$HERE/make_icon.swift" "$BUILD/icon_1024.png"
for s in 16 32 128 256 512; do
    sips -z $s $s "$BUILD/icon_1024.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    d=$((s * 2))
    sips -z $d $d "$BUILD/icon_1024.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"

# Ad-hoc signature: enough to run the app on this Mac.
codesign --force --deep --sign - "$APP"
echo "Built $APP"
