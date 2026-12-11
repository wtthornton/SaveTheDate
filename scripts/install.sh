#!/usr/bin/env bash
# Make this checkout ready for scripts/check.sh: its own .venv, the dev dependencies,
# and the browser the visual tests drive. Safe to run again after a stopped run.
set -euo pipefail

if (($#)); then
    echo "usage: scripts/install.sh" >&2
    exit 2
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."

uv venv --allow-existing --python 3.12 .venv
# --python, or an activated environment from another checkout would take the install.
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/playwright install chromium
