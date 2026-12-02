#!/bin/bash
# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

# Entry point the shared uw-it-aca/actions CI runs inside app-test-container.
# CI mounts the checkout at /coverage to collect the coverage data file.
set -e
cd /app
if [ -d /coverage ] && [ -w /coverage ]; then
    export COVERAGE_FILE=/coverage/.coverage.kb-mcp
else
    export COVERAGE_FILE=/tmp/.coverage
fi
python -m coverage run -m pytest -q -p no:cacheprovider
python -m coverage report --skip-empty | tail -1
