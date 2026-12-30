#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"

if [[ "${COLLAB_PEER_PREVIEW:-}" == 1 && -z "${COLLAB_PREVIEW_PORT:-}" ]]; then
  export COLLAB_PREVIEW_PORT=18892
fi
APP="build/CollabOverlay.app"
TMP_APP="build/.CollabOverlay.app.tmp"
BUNDLE_ID="${COLLAB_BUNDLE_ID:-io.github.collab.overlay}"
if [[ -n "${COLLAB_PREVIEW_PORT:-}" ]]; then
  [[ "$COLLAB_PREVIEW_PORT" == <1024-65535> && "$COLLAB_PREVIEW_PORT" != 18790 ]] || { echo "预览版需使用独立的本机端口"; exit 1; }
  BUNDLE_ID="io.github.collab.overlay.preview"
  APP="build/Collab Preview.app"
  TMP_APP="build/.CollabPreview.app.tmp"
  PREVIEW_TITLE="Collab 2.0 · 本机预览"
  if [[ "${COLLAB_PEER_PREVIEW:-}" == 1 ]]; then
    BUNDLE_ID="io.github.collab.overlay.peers"
    APP="build/Collab Devices.app"
    TMP_APP="build/.CollabDevices.app.tmp"
    PREVIEW_TITLE="Collab 2.0 · 跨设备预览"
  fi
fi
command -v swiftc >/dev/null || { echo "需要先安装 Xcode 命令行工具：xcode-select --install"; exit 1; }

VERSION="$(PYTHONPATH=../src python3 -B -S -c 'from collab import __version__; print(__version__)')"

# Keep both CFBundle version strings numeric even for a Python pre-release.
MARKETING_VERSION="${VERSION%%[abrc]*}"
[[ "$MARKETING_VERSION" == <->.<->.<-> ]] || { echo "版本号格式错误"; exit 1; }

mkdir -p build
rm -rf "$TMP_APP"
mkdir -p "$TMP_APP/Contents/MacOS" "$TMP_APP/Contents/Resources"

ARCH="$(uname -m)"
swiftc -O -target "${ARCH}-apple-macos13" \
  -o "$TMP_APP/Contents/MacOS/CollabOverlay" \
  Sources/main.swift \
  -framework AppKit -framework WebKit

mkdir -p "$TMP_APP/Contents/Helpers"
swiftc -O -target "${ARCH}-apple-macos13" \
  -o "$TMP_APP/Contents/Helpers/CollabConsent" \
  Sources/Consent.swift \
  -framework AppKit -framework LocalAuthentication
codesign --force --sign - "$TMP_APP/Contents/Helpers/CollabConsent"

cat > "$TMP_APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>${BUNDLE_ID}</string>
  <key>CFBundleName</key><string>CollabOverlay</string>
  <key>CFBundleExecutable</key><string>CollabOverlay</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${MARKETING_VERSION}</string>
  <key>CFBundleVersion</key><string>${MARKETING_VERSION}</string>
  <key>CollabVersion</key><string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSUIElement</key><true/>
  <key>NSAppTransportSecurity</key><dict>
    <key>NSAllowsLocalNetworking</key><true/>
  </dict>
</dict></plist>
PLIST

if [[ -n "${COLLAB_PREVIEW_PORT:-}" ]]; then
  INFO="$TMP_APP/Contents/Info.plist"
  /usr/bin/plutil -insert CollabPreviewPort -integer "$COLLAB_PREVIEW_PORT" "$INFO"
  /usr/bin/plutil -insert CFBundleDisplayName -string "$PREVIEW_TITLE" "$INFO"
fi
if [[ -n "${COLLAB_MEDIA_BIN:-}" ]]; then
  [[ "$COLLAB_MEDIA_BIN" = /* && -x "$COLLAB_MEDIA_BIN/ffmpeg" && -x "$COLLAB_MEDIA_BIN/ffprobe" ]] || { echo "需提供 FFmpeg 和 ffprobe 的绝对目录"; exit 1; }
  /usr/bin/plutil -insert CollabMediaBin -string "$COLLAB_MEDIA_BIN" "$TMP_APP/Contents/Info.plist"
fi
codesign --force --sign - "$TMP_APP"
rm -rf "$APP"
mv "$TMP_APP" "$APP"
echo "打包完成：$PWD/$APP"
