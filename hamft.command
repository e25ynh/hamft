#!/bin/bash
# Double-click this file in Finder to start hamft (Terminal opens, the web page opens by itself).
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
python3 hamft.py
echo
echo "hamft stopped. You can close this window."
