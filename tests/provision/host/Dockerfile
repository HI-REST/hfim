# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

# The Test Host: a disposable Debian 12 machine
# with systemd as PID 1 and its own Docker Engine, for the live tests in
# tests/provision/live. It plays a fresh Server: /etc/hfim, /opt/hfim, /srv/hfim
# and the fim-* accounts live inside it, never on the machine that runs it.
#
# tests/provision/live/run-in-host.sh builds and starts it (privileged, its
# /var/lib/docker on a named volume, the sandbox mounted at /sandbox).
#
# /etc/hfim-disposable-host marks it disposable: the live and loopback tests
# wipe the Server of the machine they run on, and without this root-owned
# file they skip (tests/disposable_host.py). Never create it on a real Server.
FROM debian:bookworm

ENV container=docker DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        systemd systemd-sysv dbus ca-certificates curl gnupg \
        python3 python3-venv python3-pip git openssh-server sudo rsync \
        util-linux procps iproute2 iptables \
    && install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
        > /etc/apt/sources.list.d/docker.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
    && rm -rf /var/lib/apt/lists/*

# systemd in a container: no consoles, no udev, no kernel mounts it cannot make.
RUN systemctl mask getty@tty1.service console-getty.service systemd-udevd.service \
        systemd-udev-trigger.service sys-kernel-debug.mount sys-kernel-tracing.mount \
        systemd-logind.service \
    && systemctl enable docker.service ssh.service \
    && git config --system --add safe.directory '*' \
    && printf 'The hfim Test Host: the live provision and loopback tests may wipe it.\n' \
        > /etc/hfim-disposable-host \
    && chmod 0644 /etc/hfim-disposable-host

STOPSIGNAL SIGRTMIN+3
VOLUME /var/lib/docker /var/lib/containerd
CMD ["/sbin/init"]
