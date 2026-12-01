#!/bin/bash
# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

# Entry point the shared uw-it-aca/actions CI runs inside app-test-container.
set -e
cd /app
python -m pytest -q -p no:cacheprovider
