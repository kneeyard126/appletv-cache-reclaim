#!/usr/bin/env bash
# Pure Xcode build script for Apple TV Cache Reclaim (.app + .ipa)
# Requires only Xcode command-line tools (no third-party build systems).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAW_OUT_DIR="${1:-${PWD}/build}"
mkdir -p "${RAW_OUT_DIR}"
OUT_DIR="$(cd "${RAW_OUT_DIR}" && pwd)"

BUNDLE_ID="${BUNDLE_ID:-com.example.appletv.cachereclaim}"
DISPLAY_NAME="${DISPLAY_NAME:-CacheReclaim}"
EXECUTABLE_NAME="${EXECUTABLE_NAME:-TVStorageReclaim}"
MIN_OS_VERSION="${MIN_OS_VERSION:-16.0}"

SDK_PATH="$(xcrun --sdk appletvos --show-sdk-path)"
SDK_VERSION="$(xcrun --sdk appletvos --show-sdk-version)"
SDK_NAME="appletvos${SDK_VERSION}"

APP_DIR="${OUT_DIR}/Payload/${EXECUTABLE_NAME}.app"
ASSETS_SRC="${OUT_DIR}/Assets.xcassets"
PARTIAL_PLIST="${OUT_DIR}/assetcatalog_generated_info.plist"
IPA_PATH="${OUT_DIR}/${EXECUTABLE_NAME}-unsigned.ipa"

rm -rf "${OUT_DIR}/Payload" "${ASSETS_SRC}" "${IPA_PATH}"
mkdir -p "${APP_DIR}"

echo "[1/5] Generating layered tvOS icon & Top Shelf assets..."
swift "${SCRIPT_DIR}/make_icon.swift" "${ASSETS_SRC}"

echo "[2/5] Compiling Assets.xcassets with actool..."
xcrun actool \
  --compile "${APP_DIR}" \
  --platform appletvos \
  --target-device tv \
  --minimum-deployment-target "${MIN_OS_VERSION}" \
  --app-icon "AppIcon" \
  --output-partial-info-plist "${PARTIAL_PLIST}" \
  --errors --warnings \
  "${ASSETS_SRC}" >/dev/null

echo "[3/5] Verifying compiled Assets.car via assetutil..."
xcrun assetutil --info "${APP_DIR}/Assets.car" | grep -q '"App Icon"'

echo "[4/5] Rendering Info.plist & compiling arm64 tvOS binary..."
python3 - "${SCRIPT_DIR}/Info.plist.template" "${APP_DIR}/Info.plist" \
  "${BUNDLE_ID}" "${DISPLAY_NAME}" "${EXECUTABLE_NAME}" "${MIN_OS_VERSION}" "${SDK_VERSION}" "${SDK_NAME}" <<'PY'
import pathlib, sys
tpl_path, out_path, bid, dname, ename, min_os, sdk_ver, sdk_name = sys.argv[1:]
text = pathlib.Path(tpl_path).read_text(encoding="utf-8")
repls = {
    "{{BUNDLE_ID}}": bid,
    "{{DISPLAY_NAME}}": dname,
    "{{EXECUTABLE_NAME}}": ename,
    "{{VERSION}}": "1.0.0",
    "{{BUILD_NUMBER}}": "1",
    "{{MIN_OS_VERSION}}": min_os,
    "{{SDK_VERSION}}": sdk_ver,
    "{{SDK_NAME}}": sdk_name,
}
for k, v in repls.items():
    text = text.replace(k, v)
pathlib.Path(out_path).write_text(text, encoding="utf-8")
PY
plutil -lint "${APP_DIR}/Info.plist" >/dev/null

xcrun --sdk appletvos clang \
  -arch arm64 \
  -isysroot "${SDK_PATH}" \
  -mtvos-version-min="${MIN_OS_VERSION}" \
  -fobjc-arc \
  -O2 -Wall -Wextra \
  -framework UIKit -framework Foundation \
  "${SCRIPT_DIR}/main.m" \
  -o "${APP_DIR}/${EXECUTABLE_NAME}"

echo "[5/5] Packaging unsigned IPA..."
(cd "${OUT_DIR}" && zip -qr "${IPA_PATH}" Payload)

echo "BUILD_OK app=${APP_DIR} ipa=${IPA_PATH}"
