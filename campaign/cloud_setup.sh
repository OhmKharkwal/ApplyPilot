#!/usr/bin/env bash
# Idempotent cloud bootstrap for Claude Code cloud routines (Ubuntu image).
# Use it as the environment "setup script" too: then each run starts warm.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

if ! command -v applypilot >/dev/null 2>&1 || ! python3 -c "import applypilot.campaign" 2>/dev/null; then
  python3 -m pip install -q --disable-pip-version-check -e . >/dev/null 2>&1 \
    || python3 -m pip install -q --break-system-packages -e . >/dev/null
fi
# Headless Chromium for PDF rendering + scripted form filling (one browser for both).
if ! ls ~/.cache/ms-playwright 2>/dev/null | grep -q chromium; then
  python3 -m patchright install --with-deps chromium >/dev/null 2>&1 \
    || python3 -m patchright install chromium >/dev/null
fi
# Cloud sessions run on the subscription; an API key here would switch billing. Never use one.
unset ANTHROPIC_API_KEY || true
echo "cloud_setup: ok"
