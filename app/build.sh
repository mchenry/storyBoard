#!/bin/bash
# Builds storyBoard.app in the project folder (double-click it to start everything; also the
# window ./run.sh --app opens) from storyBoard.swift, with
# the icon drawn by make_icon.py. Needs Xcode or its Command Line Tools (swiftc), and the
# project's .venv (Pillow) for the icon. run.sh calls this when the app is missing or stale.
set -e
cd "$(dirname "$0")"
root="$(cd .. && pwd)"
out="$root/storyBoard.app"
rm -rf build "$out"
mkdir -p build/tmp/storyBoard.iconset "$out/Contents/MacOS" "$out/Contents/Resources"

../.venv/bin/python make_icon.py build/tmp/icon.png
for s in 16 32 128 256 512; do
  sips -z $s $s build/tmp/icon.png --out "build/tmp/storyBoard.iconset/icon_${s}x${s}.png" >/dev/null
  sips -z $((s * 2)) $((s * 2)) build/tmp/icon.png --out "build/tmp/storyBoard.iconset/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns build/tmp/storyBoard.iconset -o "$out/Contents/Resources/storyBoard.icns"

cat > "$out/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>storyBoard</string>
  <key>CFBundleDisplayName</key><string>storyBoard</string>
  <key>CFBundleIdentifier</key><string>local.storyboard.app</string>
  <key>CFBundleExecutable</key><string>storyBoard</string>
  <key>CFBundleIconFile</key><string>storyBoard</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>SBProjectRoot</key><string>__ROOT__</string>
  <key>SBPort</key><string>8100</string>
  <key>LSMinimumSystemVersion</key><string>12.3</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
</dict>
</plist>
EOF

/usr/bin/sed -i '' "s|__ROOT__|$root|" "$out/Contents/Info.plist"
swiftc -O -o "$out/Contents/MacOS/storyBoard" storyBoard.swift
codesign --force --sign - "$out" >/dev/null 2>&1 || true   # ad-hoc signature, for this Mac
rm -rf build
echo "built $out"
