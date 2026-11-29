# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""In-memory adapters and a fixture campaign repository for the artifact tests.

A Repo is a small campaign repository on disk (sources, a file its
campaigns include, a fake Build). Every port is a fake that reads the Repo's
attributes, so one test changes one Input by changing one attribute or one
file, then asks the real StalenessService.
"""
import copy
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fim.core.artifacts import (ContentHasher, InputFingerprint, LoadedCampaign,
                                LocalArtifactStore, PlanRequest, StalenessService)
from fim.core.artifacts.hashing import hash_bytes
from fim.core.artifacts.inputs import template_toolchain

BASE_CONFIG = {
    "benchmark": "zephyr_pi",
    "arch": "riscv64",
    "num_cores": 5,
    "qemu_machine": "microchip-icicle-kit",
    "injection_mode": "breakpoint",
    "observable_outputs": ["pi_digits"],
    "elf_path": "build/zephyr_pi/zephyr.elf",
    "firmware_path": "build/zephyr_pi/hss.elf",
    "sd_image_path": "build/zephyr_pi/sd.img",
    "seed": 1234,
    "num_injections": 100,
    "fault": "register",
    "timeout": 30,
    "num_workers": 4,
    "output_dir": "results",
    "log_level": "INFO",
}

BASE_BOARD = {
    "cpu.clusters": 2,
    "cpu.harts": [{"hart": 0, "cluster": 0}, {"hart": 1, "cluster": 1}],
    "cpu.clock_hz": 600000000,
    "emulation.exit_device": "none",
    "emulation.boot_seconds": 90,
    "emulation.requires_qemu_patches": ["sdhci-v4-sdma"],
}


class FakeEnvironment:
    def __init__(self, values: Optional[Dict[str, str]] = None):
        self.values = dict(values or {})
        self.asked: set = set()

    def get(self, name: str) -> Optional[str]:
        self.asked.add(name)
        return self.values.get(name)


class Repo:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.configs: Dict[str, Dict[str, Any]] = {"c": copy.deepcopy(BASE_CONFIG)}
        self.board: Dict[str, Any] = copy.deepcopy(BASE_BOARD)
        self.toolchain: List[InputFingerprint] = [
            InputFingerprint("toolchain", "build_mode", "image"),
            InputFingerprint("toolchain", "image", "sha256:dockerfile-v1"),
        ]
        self.toolchain_block: Optional[Dict[str, Any]] = None
        self.sim_value = "image:sha256:qemu-build-1"
        self.build_command: Optional[str] = "tools/build_all.sh"
        self.env = FakeEnvironment()
        self.write("benchmarks/zephyr_pi/src/main.c", "int main(void) { return 0; }\n")
        # What every campaign of zephyr_pi shares: an included
        # file under campaigns/, not a fim.yaml in the benchmark directory.
        self.write("campaigns/zephyr_pi/zephyr_pi.yaml",
                   "benchmark: zephyr_pi\nobservable_outputs: [pi_digits]\n")
        self.write("benchmarks/common/fim_zephyr.c", "void fim_exit(int c) {}\n")
        self.write("hfim.yaml", "template: polarfire\n")
        self.write("board.yaml", "cpu: {clusters: 2}\n")
        self.write("campaigns/c.yaml", "benchmark: zephyr_pi\n")

    def write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def campaign(self, name: str = "c", **changes) -> Path:
        """A campaign file `name`, a copy of `c` with `changes` applied."""
        if name not in self.configs:
            self.configs[name] = copy.deepcopy(self.configs["c"])
        self.configs[name].update(changes)
        for k, v in list(self.configs[name].items()):
            if v is None:
                del self.configs[name][k]
        return self.write(f"campaigns/{name}.yaml", f"# {name}\n")

    def request(self, name: str = "c", **kw) -> PlanRequest:
        return PlanRequest(self.root / "campaigns" / f"{name}.yaml", **kw)

    # -- fake Toolchain run --------------------------------------------------

    def build(self, svc: StalenessService, name: str = "c") -> None:
        """Compile: the outputs follow the Program, then the Build Record."""
        src = b"".join(p.read_bytes() for p in sorted((self.root / "benchmarks").rglob("*.c")))
        out = self.root / "build" / "zephyr_pi"
        out.mkdir(parents=True, exist_ok=True)
        (out / "zephyr.elf").write_bytes(b"ELF" + src)
        (out / "hss.elf").write_bytes(b"HSS-1")
        (out / "sd.img").write_bytes(b"GPT-1")
        record = svc.record("build", self.request(name))
        svc.store.publish_build_record(out, "qemu-bare", record)

    def measure(self, svc: StalenessService, name: str = "c") -> Path:
        record = svc.record("golden", self.request(name))
        return svc.store.publish_golden(
            "zephyr_pi", record, lambda d: (d / "trace.json").write_text("{}"))


class FakeLoader:
    def __init__(self, repo: Repo):
        self.repo = repo

    def load(self, campaign: Path) -> LoadedCampaign:
        name = Path(campaign).stem
        config = copy.deepcopy(self.repo.configs[name])
        root = self.repo.root
        included = root / "campaigns" / config["benchmark"] / f"{config['benchmark']}.yaml"
        return LoadedCampaign(
            path=Path(campaign), root=root, benchmark=config["benchmark"], config=config,
            template={}, sources=(Path(campaign), included, root / "hfim.yaml",
                                  root / "board.yaml"))


class FakeProgram:
    def __init__(self, repo: Repo):
        self.repo = repo

    def benchmark_source(self, lc):
        return [lc.root / "benchmarks" / lc.benchmark]

    def shared_source(self, lc):
        shared = lc.root / "benchmarks" / "common"
        return [shared] if shared.exists() else []

    def build_target(self, lc):
        return "qemu-bare"

    def build_command(self, lc):
        return self.repo.build_command


class FakeToolchain:
    def __init__(self, repo: Repo):
        self.repo = repo

    def fingerprints(self, lc):
        if self.repo.toolchain_block is None:
            return list(self.repo.toolchain)
        hasher = ContentHasher()
        return template_toolchain(
            self.repo.toolchain_block, self.repo.env, lc.root, hasher.hash_file,
            git_state=lambda p: (p / "COMMIT").read_text().strip(),
            command_output=lambda cmd: b"west v1.2.0")


class FakeOutputs:
    def build_dir(self, lc):
        return lc.root / "build" / lc.benchmark

    def files(self, lc):
        cfg = lc.config
        get = lambda k: (lc.root / cfg[k]) if cfg.get(k) else None
        return {"program_elf": get("elf_path"), "firmware": get("firmware_path"),
                "boot_image": get("sd_image_path")}


class FakeSimulator:
    def __init__(self, repo: Repo):
        self.repo = repo

    def fingerprint(self, lc):
        return InputFingerprint("simulator", "hfim-sim-qemu@9.2.3", self.repo.sim_value)


class FakeBoard:
    def __init__(self, repo: Repo):
        self.repo = repo

    def properties(self, lc):
        return copy.deepcopy(self.repo.board)


def make_service(repo: Repo, **kw) -> StalenessService:
    return StalenessService(
        loader=FakeLoader(repo), program=FakeProgram(repo), toolchain=FakeToolchain(repo),
        outputs=FakeOutputs(), simulator=FakeSimulator(repo), board=FakeBoard(repo),
        environment=repo.env, store=LocalArtifactStore(repo.root),
        hasher=kw.pop("hasher", None) or ContentHasher(), **kw)


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path / "repo")


@pytest.fixture
def svc(repo) -> StalenessService:
    return make_service(repo)


def keys(svc: StalenessService, repo: Repo, name: str = "c") -> Dict[str, str]:
    """Build, Golden and Checkpoint Record Keys for campaign `name`."""
    req = repo.request(name)
    out = {"build": svc.record("build", req).key, "golden": svc.record("golden", req).key}
    try:
        out["checkpoint"] = svc.record("checkpoint", req).key
    except ValueError:
        pass
    return out


__all__ = ["Repo", "FakeEnvironment", "make_service", "keys", "hash_bytes"]


# -- a repository read through the real adapters -----------------------------

@pytest.fixture
def real(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    return RealRepo(tmp_path, monkeypatch, kind="template")


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    return RealRepo(tmp_path, monkeypatch, kind="sdk")


def kinds(svc: StalenessService, repo: Repo, name: str = "c", **kw):
    """{artifact: action} of the plan for campaign `name`."""
    return dict(svc.plan(repo.request(name, **kw)).kinds())
