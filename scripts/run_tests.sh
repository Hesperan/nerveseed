#!/bin/sh
# Offline tests. The real-Hermes tests run only if the Hermes app is installed (network denied, home unreadable).
cd "$(dirname "$0")/.." || exit 2
exec "${NERVESEED_PYTHON:-python3}" -B -m unittest discover -s test
