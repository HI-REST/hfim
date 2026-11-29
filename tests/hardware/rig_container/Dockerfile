# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

# The Spike rig of the hardware backend's live tests, as an image: any Linux or
# macOS machine with Docker runs their live gates (run.sh). Nothing in it
# depends on the machine that builds it; amd64 and arm64 both build
# natively.
#
#   Spike       riscv-isa-sim at a pinned commit with its softfloat
#               submodule, built from source with one make job per 2 GB
#               (more runs Docker Desktop's 8 GB VM out of memory), in
#               ~/opt/spike (where the live tests look for it)
#   OpenOCD     Debian's 0.12.0. Both probe packages the gates use
#               (hfim-probe-openocd, and hfim-probe-openocd-esp32 whose
#               install.sh fetches Espressif's build with a pinned sha256)
#               are installed by `hfim probe install` at run time (inside.sh)
#   toolchain   gdb-multiarch and riscv64-unknown-elf-gcc for the rig bench
# Not in it: hfim. run.sh copies the tree under test in at run time,
# so the image serves every tree.
FROM debian:bookworm

ARG SPIKE_COMMIT=2c300cd90eb74bb79f3fcdd58596a6f8d842d01c

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git rsync procps \
        build-essential device-tree-compiler libboost-regex-dev libboost-system-dev \
        openocd gdb-multiarch gcc-riscv64-unknown-elf \
        libusb-1.0-0 libhidapi-hidraw0 \
        python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m rig
USER rig
WORKDIR /home/rig

RUN git init -q spike-src \
    && git -C spike-src fetch -q --depth 1 https://github.com/riscv-software-src/riscv-isa-sim "${SPIKE_COMMIT}" \
    && git -C spike-src checkout -q FETCH_HEAD \
    && git -C spike-src submodule update -q --init --depth 1 \
    && mkdir spike-src/build && cd spike-src/build \
    && ../configure --prefix=/home/rig/opt/spike >/dev/null \
    && jobs=$(awk -v n="$(nproc)" '/MemTotal/{j=int($2/2097152); print (j<1?1:(j>n?n:j))}' /proc/meminfo) \
    && make -j"$jobs" >/dev/null && make install >/dev/null \
    && cd /home/rig && rm -rf spike-src

ENV PATH=/home/rig/opt/spike/bin:$PATH

# run.sh starts the container as the calling user, so what it writes to the
# mounted /out belongs to that user; any uid may work in this home.
USER root
RUN chmod 0777 /home/rig
USER rig
ENV HOME=/home/rig
