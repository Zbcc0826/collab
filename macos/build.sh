#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"

APP="build/CollabOverlay.app"
TMP_APP="build/.CollabOverlay.app.tmp"
BUNDLE_ID="${COLLAB_BUNDLE_ID:-io.github.collab.overlay}"
command -v swiftc >/dev/null || { echo "需要先安装 Xcode 命令行工具：xcode-select --install"; exit 1; }

VERSION="$(PYTHONPATH=../src python3 -B -S -c 'from collab import __version__; print(__version__)')"

mkdir -p build
rm -rf "$TMP_APP"
mkdir -p "$TMP_APP/Contents/MacOS" "$TMP_APP/Contents/Resources"

ARCH="$(uname -m)"
swiftc -O -target "${ARCH}-apple-macos13" \
  -o "$TMP_APP/Contents/MacOS/CollabOverlay" \
  Sources/main.swift \
  -framework AppKit -framework WebKit

cat > "$TMP_APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleName</key><string>CollabOverlay</string>
  <key>CFBundleExecutable</key><string>CollabOverlay</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppTransportSecurity</key><dict>
    <key>NSAllowsLocalNetworking</key><true/>
  </dict>
</dict></plist>
PLIST

codesign --force --sign - "$TMP_APP"
rm -rf "$APP"
mv "$TMP_APP" "$APP"
echo "打包完成：$PWD/$APP"
