#!/usr/bin/env bash
# Build a Chrome Web Store upload zip for CoverScene.
#
# Unlike the sideload release zip (which nests everything under a
# coverscene-<version>/ folder), the Web Store zip is flat: manifest.json
# sits at the zip root. Contents are exactly the extension runtime files
# plus icons — no tests, no README.
#
# Usage: build-store-zip.sh [output-zip]
#   Default output: <repo-root>/coverscene-store.zip
#   (repo root = two levels up from this script's directory)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
OUTPUT="${1:-$REPO_ROOT/coverscene-store.zip}"

# Files that must land in the zip, relative to the extension directory.
REQUIRED=(
  manifest.json
  core.js
  filterfile.js
  intervals.js
  content.js
  options.html
  options.js
  icons/icon16.png
  icons/icon32.png
  icons/icon48.png
  icons/icon128.png
)

missing=()
for f in "${REQUIRED[@]}"; do
  if [[ ! -f "$SCRIPT_DIR/$f" ]]; then
    missing+=("$f")
  fi
done
if (( ${#missing[@]} > 0 )); then
  echo "error: missing required file(s) in $SCRIPT_DIR:" >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi

if ! command -v zip >/dev/null 2>&1; then
  echo "error: 'zip' command not found in PATH" >&2
  exit 1
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/icons"
for f in "${REQUIRED[@]}"; do
  cp "$SCRIPT_DIR/$f" "$STAGE/$f"
done

# Make the output path absolute before cd'ing into the staging dir.
case "$OUTPUT" in
  /*) ;;
  *) OUTPUT="$PWD/$OUTPUT" ;;
esac

rm -f "$OUTPUT"
(
  cd "$STAGE"
  zip -qr "$OUTPUT" "${REQUIRED[@]}"
)

echo "Built $OUTPUT:"
unzip -l "$OUTPUT"
