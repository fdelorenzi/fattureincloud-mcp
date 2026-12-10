#!/usr/bin/env bash
# Build the MCPB bundle for Claude Desktop one-click install.
# Usage: ./scripts/build.sh
#
# The bundle uses the MCPB "uv" runtime (manifest_version 0.4): it ships only
# source + pyproject.toml + uv.lock, and Claude Desktop runs it with uv, which
# fetches Python 3.12 and the locked dependencies on the user's machine. One
# bundle therefore works on macOS, Windows and Linux (no vendored native wheels).
set -euo pipefail

cd "$(dirname "$0")/.."

if command -v mcpb >/dev/null 2>&1; then
  MCPB=(mcpb)
else
  MCPB=(npx -y @anthropic-ai/mcpb@2.1.2)
fi

echo "==> Checking uv.lock is in sync with pyproject.toml"
uv lock --check

echo "==> Cleaning previous build artifacts"
rm -rf lib/ dist/
mkdir -p dist

echo "==> Validating manifest"
"${MCPB[@]}" validate manifest.json

echo "==> Staging bundle contents"
# Pack from a staged copy so the bundle's README.md is the end-user guide,
# without touching the repo README (pyproject's readme needs a README.md there).
STAGE=dist/stage   # dist/ is in .mcpbignore, so rsync never copies the stage into itself
rsync -a --exclude-from=.mcpbignore ./ "$STAGE/"
cp docs/MCPB_README.md "$STAGE/README.md"

echo "==> Packing MCPB"
"${MCPB[@]}" pack "$STAGE" dist/fattureincloud.mcpb
rm -rf "$STAGE"

echo
echo "==> Bundle ready"
ls -lh dist/fattureincloud.mcpb
