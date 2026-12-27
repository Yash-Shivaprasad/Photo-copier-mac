#!/bin/bash
# Double-click this file in Finder to open Photo Copier.
cd "$(dirname "$0")" || exit 1

# Use the first Python that has a modern window toolkit (Tk 8.6 or newer).
for python in /opt/anaconda3/bin/python3 "$HOME/anaconda3/bin/python3" "$HOME/miniconda3/bin/python3" \
              /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
              /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3)"; do
    if [ -x "$python" ] && "$python" -c 'import sys, tkinter; sys.exit(sys.version_info < (3, 8) or tkinter.TkVersion < 8.6)' 2>/dev/null; then
        echo "Photo Copier is open. Leave this window open while it runs."
        exec "$python" photo_copier_mac.py
    fi
done

echo "Photo Copier needs Python 3.8 or newer with Tk 8.6."
echo "Install it from https://www.python.org/downloads/ and double-click this file again."
read -r -p "Press Return to close."
