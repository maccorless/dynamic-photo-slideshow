#!/bin/bash
# Install dependencies into a venv, then swap opencv-python for the SDL-free headless build.
# (pyvidplayer2 depends on opencv-python, whose macOS wheel bundles a second libSDL2 that
#  conflicts with pygame-ce. opencv-python-headless 4.12.x does not bundle it; 4.13+ does.)
# Usage: scripts/install_deps.sh /path/to/venv
set -e
VENV="${1:?usage: install_deps.sh <venv_dir>}"
cd "$(dirname "$0")/.."
"$VENV/bin/pip" install -r requirements.txt
"$VENV/bin/pip" uninstall -y opencv-python opencv-python-headless >/dev/null 2>&1 || true
"$VENV/bin/pip" install --no-deps "opencv-python-headless==4.12.0.88"
