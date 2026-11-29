# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

###############################################################################
# The Server Image of the docker Server Form.
#
# Built on the Server by `hfim server install --docker` and `hfim server
# update`, never pulled from a registry. hfim gives the build two named
# contexts besides server/:
#
#   hfim-wheel   a directory with the one hfim wheel of the Server Release
#   simulators   a directory with one checkout per simulator package of the
#                Server Plan (hfim-sim-qemu by default)
#
#   docker build -t hfim-server:<tag> --build-arg FIM_RELEASE=<Release Id> \
#       --build-context hfim-wheel=<dir> --build-context simulators=<dir> \
#       -f Dockerfile <server/ of the hfim checkout>
#
# The Simulator Form inside is native: each package is built with its own
# runtime.native.install script into /opt/hfim/sim/<name>/<version> and
# registered with `hfim sim install --no-build` in the Machine Registry
# /opt/hfim/home, as on a native Server. hfim and hfim-server live in
# /opt/hfim/.venv, the path of the systemd units.
#
# docker-compose.yml runs this image as the uid of each Server Account, with
# the account env file. No container mounts the docker socket.
###############################################################################

# ---- Stage 1: the simulator packages, native -------------------------------
# Kept apart from hfim and hfim-server, so that a Server Release that
# changes only them reuses this layer (QEMU takes a while to build).
FROM debian:bookworm-slim AS sim-build
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential ninja-build meson pkg-config python3 python3-venv \
        python3-yaml libglib2.0-dev libpixman-1-dev libslirp-dev zlib1g-dev \
        git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=simulators / /src/simulators/
# The prefix variable is the one the package declares as its native root
# (`runtime.native.root: ${HFIM_SIM_QEMU}`), so nothing here names a package.
RUN set -e; mkdir -p /opt/hfim/sim; \
    for d in /src/simulators/*/; do \
        [ -f "$d/manifest.yaml" ] || continue; \
        name=$(basename "$d"); \
        eval "$(python3 -c 'import re, sys, yaml; m = yaml.safe_load(open(sys.argv[1])); n = m["runtime"]["native"]; print("version=%s script=%s var=%s" % (m["version"], n["install"], re.search(r"\$\{(\w+)\}", str(n["root"])).group(1)))' "$d/manifest.yaml")"; \
        echo "installing $name $version natively"; \
        (cd "$d" && env "$var=/opt/hfim/sim/$name/$version" HFIM_HOME=/tmp/sim-registry "./$script"); \
    done

# ---- Stage 2: the Server Image ---------------------------------------------
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv libglib2.0-0 libpixman-1-0 libslirp0 zlib1g \
        gdb-multiarch binutils-riscv64-unknown-elf gcc-riscv64-unknown-elf \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=sim-build /opt/hfim/sim /opt/hfim/sim
COPY --from=simulators / /src/simulators/
COPY --from=hfim-wheel / /src/hfim-wheel/
COPY . /src/hfim-server/
RUN set -e; python3 -m venv /opt/hfim/.venv; \
    /opt/hfim/.venv/bin/pip install --no-cache-dir --quiet --timeout 120 --retries 10 \
        /src/hfim-wheel/*.whl /src/hfim-server; \
    for d in /src/simulators/*/; do \
        [ -f "$d/manifest.yaml" ] || continue; \
        HFIM_HOME=/opt/hfim/home HFIM_NATIVE_ROOT=/opt/hfim/sim HFIM_RUNTIME=native \
            /opt/hfim/.venv/bin/hfim sim install "$(basename "$d")" "$d" --no-build --no-update; \
    done; \
    rm -rf /src; mkdir -p /srv/hfim; chmod -R a+rX,go-w /opt/hfim

# The Release Id is part of the image, so /healthz reports the release the
# process really runs, whatever an env file says. PYTHONSAFEPATH is the -P of
# every Python process the gateway and workers start.
ARG FIM_RELEASE=unknown
ENV FIM_RELEASE=${FIM_RELEASE} \
    PATH=/opt/hfim/.venv/bin:${PATH} \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1
LABEL org.hfim.server-release=${FIM_RELEASE}
WORKDIR /srv/hfim
CMD ["python3", "-P", "-m", "hfim_server.api"]
