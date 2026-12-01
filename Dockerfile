# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

# Target names follow the shared uw-it-aca/actions CI: it builds
# `app-container` (deployed) and `app-test-container` (runs docker/test.sh).

FROM python:3.13-slim AS base

# Local mode reads bind-mounted checkouts owned by the host user, so git must
# accept repos it doesn't own. Hosted mode clones into its own directory.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system safe.directory '*'

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

FROM base AS app-container
# pip isn't needed once installed, and its vendored copies of urllib3, msgpack
# and others are what the image vulnerability scan flags.
RUN pip install --no-cache-dir . \
 && python -m pip uninstall -y pip
USER 1000
ENTRYPOINT ["kb-mcp"]
# Hosted mode by default (what the cluster runs). Local stdio use passes its
# own arguments, e.g. `--config /config/kb-sources.yml`.
CMD ["--http", "--host", "0.0.0.0"]

FROM base AS app-test-container
RUN pip install --no-cache-dir '.[test]'
COPY tests ./tests
COPY docker ./docker
USER 1000
CMD ["bash", "docker/test.sh"]
