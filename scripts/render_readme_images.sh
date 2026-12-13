#!/usr/bin/env bash
# Renders the README images with headless Chrome at 2x.
#   hero.png    from docs/images/hero.html (static)
#   console.png from a running demo: start `python -m digital_bridge serve --with-mock` first
set -euo pipefail
cd "$(dirname "$0")/.."
CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
OUT=docs/images
shoot() { # url width height output
  "$CHROME" --headless=new --disable-gpu --hide-scrollbars --force-device-scale-factor=2 \
    --virtual-time-budget=4000 --window-size="$2,$3" --screenshot="$4" "$1" >/dev/null 2>&1
  echo "wrote $4"
}
shoot "file://$PWD/$OUT/hero.html" 1600 800 "$OUT/hero.png"
if curl -fsS -o /dev/null http://127.0.0.1:8400/; then
  shoot "http://127.0.0.1:8400/" "${CONSOLE_WIDTH:-1440}" "${CONSOLE_HEIGHT:-560}" "$OUT/console.png"
else
  echo "skipped console.png: no demo on 127.0.0.1:8400" >&2
fi
