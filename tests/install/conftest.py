# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Fake remotes for the install home.

An organisation of bare repositories with release tags stands in for
GitHub: the core (hfim), hfim-sdk, the four
simulator packages and a template.
A fake `docker` and a fake `pipx` on PATH record what they were asked. No
test reaches GitHub, builds a real image or touches the real ~/.hfim:
HOME, HFIM_HOME, the working directory and the Server Plan
(HFIM_SERVER_PLAN) are all under tmp_path.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import yaml

SDK_VERSIONS = ("1.0.0", "1.1.0", "1.2.0", "1.3.0")
CORE_VERSIONS = ("1.12.0", "1.13.0", "1.14.0", "1.14.2", "2.0.0")
SIMULATORS = {
    "hfim-sim-qemu": (("9.2.2", "9.2.3"), "qemu"),
    "hfim-sim-qemu-xuantie": (("9.0.0",), "qemu"),
    "hfim-sim-gem5": (("23.0.2",), "gem5"),
    "hfim-sim-ovp": (("0.6.9",), "ovp"),
    "hfim-sim-rtl": (("0.1.0",), "rtl"),
}
TEMPLATE = "hfim-template-test"
PINS = {"core": ">=1.0,<2", "simulator": "hfim-sim-qemu-xuantie@9.0.0",
        "sdk": "hfim-sdk>=1.1,<2"}


def _env(home: Path) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return env


def git(cwd: Path, *args: str, home: Optional[Path] = None) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                       env=_env(home or Path(cwd)))
    assert r.returncode == 0, f"git {' '.join(args)} in {cwd}: {r.stderr}"
    return r.stdout.strip()


def exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def sdk_files(version: str) -> Dict[str, str]:
    return {
        "manifest.yaml": (f"name: hfim-sdk\ndescription: >-\n  The fake hfim-sdk {version} of "
                          f"the install tests.\nversion: {version}\ncore: \">=1.1,<2\"\n"
                          f"build: build.sh\n"),
        "build.sh": (f"#!/bin/sh\n# hfim-sdk {version}\nb=$(basename \"$1\")\n"
                     f"mkdir -p \"$1/build\"\nprintf 'ELF {version}' > \"$1/build/${{b}}_riscv64.elf\"\n"),
        "include/hfim.h": f"/* hfim-sdk {version} */\nvoid fim_exit(int);\n",
        "src/fim_instrumentation.c": f"/* {version} */\nvoid fim_init(void) {{}}\n",
    }


def env_name(name: str) -> str:
    return "HFIM_SIM_" + re.sub(r"[^A-Z0-9]", "_", name.upper().removeprefix("HFIM-SIM-"))


def description(name: str, version: str) -> str:
    return f"Fake {name} {version}, made for the install tests."


def sim_files(name: str, version: str, backend: str, marker: str) -> Dict[str, str]:
    var = env_name(name)
    manifest = {
        "name": name, "description": description(name, version), "version": version,
        "core": ">=1.1,<2", "backends": [backend], "sdk": {"build_target": "qemu-bare"},
        "runtime": {
            "docker": {"image": f"{name}:{version}", "root": "/opt/sim",
                       "binary": {"riscv64": "/opt/sim/bin/qemu-system-riscv64"}},
            "native": {"install": "install.sh", "root": "${" + var + "}",
                       "binary": {"riscv64": "${" + var + "}/bin/qemu-system-riscv64"}},
        },
    }
    reg = f"${{HFIM_HOME:-$HOME/.hfim}}/simulators/{name}/{version}"
    return {
        "manifest.yaml": yaml.safe_dump(manifest, sort_keys=False),
        "VERSION": marker + "\n",
        "build.sh": (f"#!/bin/sh\nset -e\necho \"BUILD OUTPUT {name} $(cat VERSION)\"\n"
                     f"echo \"$(pwd) $(cat VERSION)\" >> \"$FAKE_BUILD_LOG\"\n"
                     f"docker build -t {name}:{version} -t {name}:latest .\n"
                     f"mkdir -p \"{reg}\"\ncp manifest.yaml \"{reg}/manifest.yaml\"\n"),
        "install.sh": (f"#!/bin/sh\nset -e\necho \"INSTALL {name} into ${var}\"\n"
                       f"echo \"$(pwd) $(cat VERSION)\" >> \"$FAKE_BUILD_LOG\"\n"
                       f"mkdir -p \"${var}/bin\"\n"
                       f"printf '#!/bin/sh\\necho fake qemu\\n' > \"${var}/bin/qemu-system-riscv64\"\n"
                       f"chmod +x \"${var}/bin/qemu-system-riscv64\"\n"),
    }


class Org:
    """A directory of bare repositories, as file://<dir> names them."""

    def __init__(self, root: Path):
        self.root = root
        self.dir = root / "org"
        self.work = root / "work"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        self.url = f"file://{self.dir}"

    def _clone(self, name: str) -> Path:
        work = self.work / name
        if not work.exists():
            bare = self.dir / f"{name}.git"
            git(self.root, "init", "-q", "--bare", "-b", "main", str(bare), home=self.root)
            git(self.root, "clone", "-q", str(bare), str(work), home=self.root)
        return work

    def commit(self, name: str, files: Dict[str, Optional[str]], message: str,
               tag: Optional[str] = None) -> str:
        """Write `files` (None removes one) into the repository and push."""
        work = self._clone(name)
        for rel, text in files.items():
            p = work / rel
            if text is None:
                p.unlink()
            elif rel.endswith(".sh"):
                exe(p, text)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        git(work, "add", "-A", home=self.root)
        git(work, "commit", "-qm", message, home=self.root)
        if tag:
            git(work, "tag", "-a", tag, "-m", tag, home=self.root)
        git(work, "push", "-q", "--tags", "origin", "HEAD:main", home=self.root)
        return git(work, "rev-parse", "HEAD", home=self.root)

    def tag_commit(self, name: str, tag: str) -> str:
        return git(self.work / name, "rev-list", "-n1", tag, home=self.root)

    def tracked(self, name: str, tag: str) -> Dict[str, bytes]:
        work = self.work / name
        names = git(work, "ls-tree", "-r", "--name-only", tag, home=self.root).splitlines()
        return {n: subprocess.run(["git", "show", f"{tag}:{n}"], cwd=str(work),
                                  capture_output=True).stdout for n in names}


@pytest.fixture(scope="session")
def packages(tmp_path_factory) -> Org:
    """The package organisation, built once: its repositories are only read."""
    org = Org(tmp_path_factory.mktemp("packages"))
    for v in SDK_VERSIONS:
        org.commit("hfim-sdk", sdk_files(v), f"hfim-sdk {v}", tag=f"v{v}")
    for name, (versions, backend) in SIMULATORS.items():
        for v in versions:
            org.commit(name, sim_files(name, v, backend, v), f"{name} {v}", tag=f"v{v}")
        # main moves on past the last release: a build from main would say so
        org.commit(name, {"VERSION": "main\n"}, "work after the release")
    for v in CORE_VERSIONS:
        org.commit("hfim", {"VERSION": v}, f"hfim {v}", tag=f"v{v}")
    org.commit("hfim", {"VERSION": "main"}, "work on main")
    return org


FAKE_DOCKER = """#!/bin/sh
# A prebuilt image: `pull` fails with $FAKE_DOCKER_PULL_FAIL when it is set,
# `image inspect --format` reports the pulled image under
# $FAKE_DOCKER_PULLED_DIGEST (default: the digest it was pulled by), and
# `version` answers $FAKE_DOCKER_PLATFORM (default linux/amd64).
echo "docker $*" >> "$FAKE_DOCKER_LOG"
eval last=\\${$#}
case "$1" in
  info) exit 0 ;;
  version) echo "${FAKE_DOCKER_PLATFORM:-linux/amd64}"; exit 0 ;;
  images) cat "$FAKE_DOCKER_IMAGES" 2>/dev/null; exit 0 ;;
  pull)
    if [ -n "$FAKE_DOCKER_PULL_FAIL" ]; then echo "$FAKE_DOCKER_PULL_FAIL" >&2; exit 1; fi
    echo "${last%@*}:<none>" >> "$FAKE_DOCKER_IMAGES"
    echo "$last"
    exit 0 ;;
  tag) echo "$3" >> "$FAKE_DOCKER_IMAGES"; exit 0 ;;
  image)
    if [ "$2" = rm ]; then
      grep -vx "$3" "$FAKE_DOCKER_IMAGES" > "$FAKE_DOCKER_IMAGES.new" || true
      mv "$FAKE_DOCKER_IMAGES.new" "$FAKE_DOCKER_IMAGES"
    fi
    if [ "$2" = inspect ] && [ "$3" = --format ]; then
      echo "${last%@*}@${FAKE_DOCKER_PULLED_DIGEST:-${last#*@}}"
    fi
    exit 0 ;;
  build)
    shift
    while [ $# -gt 0 ]; do
      [ "$1" = -t ] && { echo "$2" >> "$FAKE_DOCKER_IMAGES"; shift; }
      shift
    done
    exit 0 ;;
  run)
    # `run --rm <image> <qemu> -cpu help`: the image's answer, when a test
    # wrote one under $FAKE_DOCKER_CPUS/<image>.
    [ "$5 $6" = "-cpu help" ] && cat "$FAKE_DOCKER_CPUS/$3" 2>/dev/null
    exit 0 ;;
esac
exit 0
"""

FAKE_PIPX = """#!/bin/sh
echo "pipx $*" >> "$FAKE_PIPX_LOG"
"""


class Machine:
    """One Local Machine: its home, its install home and a working directory."""

    def __init__(self, tmp: Path, packages: Org, monkeypatch):
        self.tmp, self.packages, self.mp = tmp, packages, monkeypatch
        self.user = tmp / "user"
        self.home = self.user / ".hfim"
        self.work = tmp / "work"
        self.bin = tmp / "bin"
        self.templates = Org(tmp / "templates")
        for d in (self.user, self.work, self.bin):
            d.mkdir(parents=True, exist_ok=True)
        self.docker_log = tmp / "docker.log"
        self.images = tmp / "docker-images"
        self.pipx_log = tmp / "pipx.log"
        self.build_log = tmp / "build.log"
        exe(self.bin / "docker", FAKE_DOCKER)
        exe(self.bin / "pipx", FAKE_PIPX)
        for k, v in _env(self.user).items():
            if k.startswith("GIT_") or k in ("HOME", "XDG_CONFIG_HOME"):
                monkeypatch.setenv(k, v)
        for var in ("HFIM_SDK", "HFIM_RUNTIME", "HFIM_NATIVE_ROOT", "HFIM_SIM_QEMU",
                    "HFIM_SIM_QEMU_XUANTIE", "HFIM_SIM_GEM5", "HFIM_ON", "GIT_DIR",
                    "GIT_INDEX_FILE", "GIT_WORK_TREE"):
            # Set, then removed: monkeypatch then removes it again at the end,
            # also when the code under test exported it (resolve_simulator
            # exports a native package's root into this process).
            monkeypatch.setenv(var, "")
            monkeypatch.delenv(var)
        monkeypatch.setenv("HFIM_HOME", str(self.home))
        # A Local Machine: no Server Plan. Without this, a test run on a Server
        # reads the host's own plan and judges that Server instead.
        self.server_plan = tmp / "etc" / "fim" / "server.yaml"
        monkeypatch.setenv("HFIM_SERVER_PLAN", str(self.server_plan))
        monkeypatch.setenv("HFIM_PACKAGE_ORG", packages.url)
        monkeypatch.setenv("HFIM_TEMPLATE_ORG", self.templates.url)
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(self.docker_log))
        monkeypatch.setenv("FAKE_DOCKER_IMAGES", str(self.images))
        self.cpus = tmp / "docker-cpus"
        self.cpus.mkdir()
        monkeypatch.setenv("FAKE_DOCKER_CPUS", str(self.cpus))
        # What a QEMU answered is kept per process; another machine asks again.
        from fim.core.machine_binding import _cpus_answered
        _cpus_answered.cache_clear()
        monkeypatch.setenv("FAKE_PIPX_LOG", str(self.pipx_log))
        monkeypatch.setenv("FAKE_BUILD_LOG", str(self.build_log))
        monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.chdir(self.work)

    # -- templates and campaign repositories --------------------------------

    def template(self, message: str = "the template", **pins) -> str:
        values = {**PINS, **pins}
        lines = [f"template: {TEMPLATE}", "version: 1.0.0",
                 "description: A test board, RISC-V on QEMU, for the install tests."]
        for key in ("core", "simulator", "sdk"):
            if values.get(key):
                lines.append(f"{key}: {values[key]!r}" if key != "simulator"
                             else f"{key}: {values[key]}")
        lines.append("board: board.yaml")
        files = {"hfim.yaml": "\n".join(lines) + "\n",
                 "board.yaml": "board: {name: test}\ncpu: {cores: 1}\n",
                 "benchmarks/app/src/main.c": "int main(void) { return 0; }\n",
                 "benchmarks/app/fim.yaml": "observable_outputs:\n  comparison: exact\n",
                 "campaigns/c.yaml": ("benchmark: app\nseed: 1\nnum_injections: 1\n"
                                      "target_types: [register]\ntarget_registers: [x10]\n"
                                      "fault_model: single_bit_flip\ntimeout: 10\n")}
        return self.templates.commit(TEMPLATE, files, message)

    def repository(self, name: str = "mine", **pins) -> Path:
        """A campaign repository `hfim init` made from the test template."""
        from fim.cli import main
        self.template(**pins)
        dest = self.work / name
        assert main(["init", TEMPLATE, str(dest), "--no-install"]) == 0
        return dest

    # -- what the machine holds ---------------------------------------------

    def tree(self, root: Path, skip: tuple = ()) -> Dict[str, bytes]:
        out = {}
        for p in sorted(Path(root).rglob("*")) if Path(root).exists() else []:
            rel = str(p.relative_to(root))
            if any(rel == s or rel.startswith(s + "/") for s in skip):
                continue
            out[rel] = os.readlink(p).encode() if p.is_symlink() else (
                p.read_bytes() if p.is_file() else b"<dir>")
        return out

    def docker_calls(self) -> List[str]:
        return self.docker_log.read_text().splitlines() if self.docker_log.exists() else []

    def clone(self, name: str, dest: Path, ref: Optional[str] = None) -> Path:
        git(self.tmp, "clone", "-q", str(self.packages.dir / f"{name}.git"), str(dest),
            home=self.user)
        if ref:
            git(dest, "checkout", "-q", ref, home=self.user)
        return dest


@pytest.fixture
def machine(tmp_path, packages, monkeypatch) -> Machine:
    return Machine(tmp_path, packages, monkeypatch)


@pytest.fixture
def core_1_13(monkeypatch):
    """This hfim says it is 1.13.0, whatever the release, so a template
    range `>=1.14,<2` stays outside it."""
    import fim
    monkeypatch.setattr(fim, "__version__", "1.13.0")


def run(capsys, *argv: str):
    """`hfim <argv>` in this process: (exit code, stdout, stderr)."""
    from fim.cli import main
    rc = main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


def commands(text: str) -> List[str]:
    """The command each "not installed" line ends in: its last `...`."""
    found = []
    for line in text.splitlines():
        if re.search(r"not installed|outside the .* this template pins", line, re.I):
            m = re.search(r"`([^`]+)`\.?\s*$", line.rstrip())
            assert m, f"a not-installed line that does not end in a command: {line!r}"
            found.append(m.group(1))
    return found


def run_command(capsys, command: str):
    """A printed `hfim ...` command, run as typed."""
    words = shlex.split(command)
    assert words[0] == "hfim", command
    return run(capsys, *words[1:])
