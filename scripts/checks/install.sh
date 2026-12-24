#!/usr/bin/env bash
# Horizon check: a project-local virtualenv with the package and dev tools.
set -euo pipefail
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --disable-pip-version-check -e '.[dev]'
# The claude-cli adapter's runner image (container/Containerfile): built only when the pinned
# image is missing, never re-pinned here. A host without Podman or Docker skips it.
if command -v podman >/dev/null || command -v docker >/dev/null; then
  scripts/build-image --if-missing || echo "install: runner image not built; see scripts/build-image" >&2
fi
