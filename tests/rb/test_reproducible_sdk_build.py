# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The same code builds the same ELF.

Two builds of the same source must not differ: the wall-clock time in the
ELF, gcc's random temporary object name in the symbol table, or the build
directory in DWARF would give one benchmark a new Golden key on every
rebuild. These tests build the nezha benchmark twice,
in two directories whose absolute paths differ, at least two seconds
apart, inside the simulator image the way hfim builds, and require
the same bytes and the same Golden key.

They need Docker, the hfim-sim-qemu:9.2.3 image, an hfim-sdk checkout of
1.4 or later and the nezha template checkout beside this repository (or
HFIM_SDK_SOURCE / HFIM_NEZHA_SOURCE). Without them they skip.
"""
import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "hfim-sim-qemu:9.2.3"


def _beside(env: str, *names: str) -> Path:
    if os.environ.get(env):
        return Path(os.environ[env])
    for d in ROOT.parents:
        for name in names:
            if (d / name / ("manifest.yaml" if name == "hfim-sdk" else "hfim.yaml")).is_file():
                return d / name
    return ROOT.parent / names[0]


def _image_ready() -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE],
                              capture_output=True).returncode == 0
    except OSError:
        return False


SDK = _beside("HFIM_SDK_SOURCE", "hfim-sdk")
NEZHA = _beside("HFIM_NEZHA_SOURCE", "hfim-template-nezha-c906-qemu", "hfim-template-nezha-c906")
pytestmark = pytest.mark.maintainer


def _sdk_version() -> tuple:
    v = str(yaml.safe_load((SDK / "manifest.yaml").read_text())["version"])
    return tuple(int(x) for x in v.split(".")[:2])


def _copy(dest: Path) -> Path:
    """The parts of the template a build reads, in a directory of its own."""
    dest.mkdir(parents=True)
    for part in ("benchmarks", "startup", "hfim.yaml", "board.yaml"):
        src = NEZHA / part
        (shutil.copytree if src.is_dir() else shutil.copy2)(src, dest / part)
    shutil.rmtree(dest / "benchmarks" / "fibonacci" / "build", ignore_errors=True)
    return dest


def _build(repo: Path, arch: str) -> Path:
    from fim.cli import _in_image
    cc = {"riscv64": "riscv64-unknown-elf-gcc", "aarch64": "aarch64-linux-gnu-gcc"}[arch]
    bench = repo / "benchmarks" / "fibonacci"
    args = ["--arch", arch, "--target", "qemu-bare", "--settings-given", "--optflag", "O1",
            "--runtime", "nostdlib", "--cc", cc, "--startup", str(repo / "startup" / arch),
            "--git-dirty", "false"]
    done = subprocess.run(_in_image(IMAGE, bench, SDK, args), capture_output=True, text=True)
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return bench / "build" / f"fibonacci_{arch}.elf"


@pytest.fixture(scope="module")
def builds(tmp_path_factory):
    if not (SDK / "manifest.yaml").is_file() or not (NEZHA / "hfim.yaml").is_file():
        pytest.skip("requires the SDK and Nezha template (HFIM_SDK_SOURCE, HFIM_NEZHA_SOURCE)")
    if not _image_ready():
        pytest.skip(f"needs Docker and {IMAGE}")
    if _sdk_version() < (1, 4):
        pytest.skip(f"hfim-sdk at {SDK} is older than 1.4")
    base = tmp_path_factory.mktemp("rb")
    a = _copy(base / "a")
    b = _copy(base / "a-much-longer-directory-name" / "nested" / "b")
    out = {}
    for arch in ("riscv64", "aarch64"):
        first = _build(a, arch)
        time.sleep(2.1)
        out[arch] = (first, _build(b, arch))
    return {"a": a, "b": b, "elfs": out}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("arch", ["riscv64", "aarch64"])
def test_two_builds_are_byte_identical(builds, arch):
    first, second = builds["elfs"][arch]
    assert _sha(first) == _sha(second)


@pytest.mark.parametrize("arch", ["riscv64", "aarch64"])
def test_nothing_of_time_or_place_is_in_the_elf(builds, arch):
    from elftools.elf.elffile import ELFFile
    from elftools.elf.sections import SymbolTableSection
    for elf in builds["elfs"][arch]:
        data = elf.read_bytes()
        for place in (builds["a"], builds["b"], SDK):
            assert str(place).encode() not in data, f"{place} in {elf}"
        with elf.open("rb") as f:
            e = ELFFile(f)
            names = [s.name for s in e.iter_sections()]
            assert ".fim_provenance" not in names
            assert ".note.gnu.build-id" not in names
            files = [sym.name for s in e.iter_sections() if isinstance(s, SymbolTableSection)
                     for sym in s.iter_symbols() if sym["st_info"]["type"] == "STT_FILE"]
            assert not [n for n in files if n.startswith("cc") and n.endswith(".o")], files


def test_the_build_record_sits_beside_the_elf(builds):
    import json
    for elf in builds["elfs"]["riscv64"]:
        record = json.loads(Path(f"{elf}.build.json").read_text())
        assert record["benchmark"] == "fibonacci" and record["build_time"]
        assert record["git"] == "not a repository"
