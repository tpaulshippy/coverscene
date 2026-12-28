#!/usr/bin/env bash
# Clone + build the tart fork that can install/boot Windows 11 ARM on
# Virtualization.framework, from source at a pinned commit, and ad-hoc
# codesign it with the virtualization entitlement.
#
# Why from source: the fork publishes a prebuilt preview binary; building
# the pinned commit ourselves avoids running an unrelated third-party binary.
# Upstream context: Mustafa Akin, "Running Windows 11 and Server 2025 with
# macOS Virtualization.framework" (mustafaakin.dev/blog/windows-on-tart).
set -euo pipefail

SRC="${TART_SRC:-$HOME/.cache/syft-tart-src}"
PINNED="e4c623c3fa1f81f9f9befc6cdc16f54b86b6ef47"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ ! -d "$SRC/.git" ]; then
  git clone --depth 1 --branch windows-guest-extras \
    https://github.com/mustafaakin/tart.git "$SRC"
fi
cd "$SRC"
HEAD_SHA="$(git rev-parse HEAD)"
if [ "$HEAD_SHA" != "$PINNED" ]; then
  echo "WARNING: tart fork HEAD is $HEAD_SHA, expected pinned $PINNED" >&2
  echo "(branch may have moved; continuing with current HEAD)" >&2
fi

swift build -c release
codesign --force --sign - \
  --entitlement "$HERE/../entitlements.plist" \
  .build/release/tart

echo "Built: $SRC/.build/release/tart"
echo "Usage: TART_HOME=<vm-dir> $SRC/.build/release/tart create win11 --from-iso <Win11_ARM64.iso> --disk-size 64"
