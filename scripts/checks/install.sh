#!/usr/bin/env bash
# Horizon check: a project-local virtualenv with the package and dev tools.
set -euo pipefail
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -e '.[dev]'
