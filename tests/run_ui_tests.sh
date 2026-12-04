#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Test runner for the Tankie Pi UI package (issue #197).
#
# Single source of truth for the UI test command: CI (the `ui-tests` job in
# .github/workflows/tests.yml) and a human on a dev machine run the same line.
#
#   bash tests/run_ui_tests.sh
#   PYTHON=/path/to/venv/bin/python bash tests/run_ui_tests.sh
#
# Fully offline: FastAPI's TestClient, a fake bridge on a temp Unix socket,
# and temp config files. No Pi, no bridge, no network.
#
# Prerequisite: a venv (or the system Python) with the UI deps installed:
#   pip install -r raspberry_pi/ui/requirements-test.txt
#
# `--strict-markers` fails on any @pytest.mark.* that is not registered.
set -euo pipefail

cd "$(dirname "$0")/.."   # repo root

PY="${PYTHON:-python3}"

echo "[ui-tests] running: ${PY} -m pytest tests/ui/ -q --strict-markers"
"${PY}" -m pytest tests/ui/ -q --strict-markers
