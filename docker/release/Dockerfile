# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

# HFIM release image - public distribution build.
#
# Ships HFIM as an INSTALLED PACKAGE (built wheel -> pip install),
# never as a source tree. The build stage has the full repository; the
# runtime stage only receives the wheel it produced, so the image holds
# the tagged release and nothing else.
#
# Build:  docker build -f docker/release/Dockerfile -t hfim:release ..
#         (build context is the repo root - see build.sh for the wrapper)

# ---- Stage 1: build the wheel ----------------------------------------------
FROM python:3.11-slim AS builder

RUN pip install --no-cache-dir build

WORKDIR /src
# Only what the build actually needs - pulling in the whole repo here
# would defeat the point (this stage's layers are discarded, but a
# sloppy COPY here is still worth avoiding as a habit).
COPY pyproject.toml README.md* ./
COPY fim/ fim/

RUN python -m build --wheel --outdir /dist

# ---- Stage 2: runtime - install FROM the wheel, never from source ---------
FROM python:3.11-slim AS runtime

LABEL org.hfim.image=hfim-release

# Runtime-only system deps. GDB/QEMU are NOT baked in here - HFIM
# is the orchestration layer; it expects a simulator package (e.g. the
# separately-published hfim-sim-qemu image) to provide the actual
# QEMU/GDB binaries, matching this project's one-repo-per-template
# architecture (see fim/core/simulator_manifest.py).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /dist/*.whl /tmp/
RUN pip install --no-cache-dir /tmp/*.whl && rm -rf /tmp/*.whl

# Non-root: a release image handed to a third party should not run as
# root by default.
RUN useradd --create-home --shell /bin/bash hfim
USER hfim
WORKDIR /home/hfim

ENTRYPOINT ["hfim"]
CMD ["doctor"]
