# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

FROM python:3.13-slim AS base

# Source checkouts are bind-mounted and owned by the host user, so git must
# accept repos it doesn't own. kb-mcp only runs read-only git commands.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system safe.directory '*'

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

FROM base AS test
RUN pip install --no-cache-dir '.[test]'
COPY tests ./tests
USER 1000
CMD ["pytest", "-q"]

FROM base AS runtime
RUN pip install --no-cache-dir .
USER 1000
ENTRYPOINT ["kb-mcp"]
