#!/bin/sh
# Source checkout launcher; packaged AppImage uses its own AppRun.
HERE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$HERE/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$HERE/.venv/bin/python" -m favsentinel desktop "$@"
