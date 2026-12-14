#!/bin/bash
# Wrapper script to run the pygame-based slideshow

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV="$SCRIPT_DIR/slideshow_env"

if [ -d "$VENV" ]; then
    PYTHON_CMD="$VENV/bin/python"
else
    echo "ERROR: Virtual environment not found at $VENV"
    echo "Run: python3.13 -m venv slideshow_env && slideshow_env/bin/pip install -r requirements.txt"
    exit 1
fi

# Run the slideshow
echo "Starting Dynamic Photo Slideshow (Python $($PYTHON_CMD --version 2>&1 | cut -d' ' -f2))..."
echo "Make sure you have created the 'photoframe' album in Photos and added some photos."
echo ""
cd "$SCRIPT_DIR"
$PYTHON_CMD main_pygame.py
