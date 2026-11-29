# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A campaign repository on disk, read through the real adapters.

conftest.Repo drives the StalenessService through in-memory fakes; this one
goes through `fim.core.artifacts.adapters.service_for`, the call every
hfim caller makes. What the machine provides is faked at its edge:
a simulator package registered under HFIM_HOME (docker and native forms),
a docker image id, an SDK checkout, a compiler on PATH. The Toolchain run
is faked too: `build()` writes outputs derived from the sources.
"""
import copy
import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from fim.core.artifacts import PlanRequest
from fim.core.artifacts.adapters import service_for

CAMPAIGN = {
    "include": "app/app.yaml", "benchmark": "app", "seed": 1, "num_injections": 10, "target_types": ["register"],
    "target_registers": ["x10"], "fault_model": "single_bit_flip", "timeout": 10,
    "injection_mode": "breakpoint", "num_cores": 5, "qemu_machine": "microchip-icicle-kit",
    "simulator": "hfim-sim-qemu@9.2.3",
}

BOARD = {
    "board": {"name": "test board"},
    "cpu": {"cores": 5, "clusters": 2, "clock_hz": 600000000,
            "harts": [{"hart": 0, "cluster": 0}, {"hart": 1, "cluster": 1}]},
    "emulation": {"exit_device": "none", "boot_seconds": 90,
                  "requires_qemu_patches": ["sdhci-v4-sdma"]},
    "memory_map": {"ddr": "0x80000000"},
}

# What every campaign of app shares, in the file they include.
SHARED = ("benchmark: app\nobservable_outputs:\n  comparison: exact\n  variables:\n"
          "    - {name: result, type: uint32_t}\n")

# The template's build: outputs follow the sources, like a real one.
BUILD_ALL = """#!/bin/sh
b=$(basename "$1"); mkdir -p build/$b
cat benchmarks/common/*.c "$1"/src/*.c > build/$b/zephyr.elf
printf HSS-1 > build/$b/hss.elf
printf GPT-1 > build/$b/sd.img
"""

TEMPLATE = {
    "template": "hfim-template-test", "version": "0.1.0", "board": "board.yaml",
    "build": "tools/build_all.sh",
    "build_inputs": ["benchmarks/common", "tools/build_all.sh", "tools/Dockerfile.build"],
    "toolchain": {
        "image": "tools/Dockerfile.build",
        "native_when": "ZEPHYR_BASE",
        "native": {"binaries": ["${XPACK_CC_DIR}/riscv-none-elf-gcc"],
                   "git": ["${ZEPHYR_BASE}"],
                   "commands": ["echo west v1.2.0"]},
    },
}


def _exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class RealRepo:
    def __init__(self, tmp: Path, monkeypatch, kind: str = "template"):
        self.tmp, self.mp, self.kind = Path(tmp), monkeypatch, kind
        self.root = self.tmp / "repo"
        self.home = self.tmp / "hfim-home"
        self.image_id = "sha256:image-1"
        for var in ("HFIM_RUNTIME", "HFIM_SIM_QEMU", "HFIM_SDK", "OPTFLAG",
                    "HFIM_NO_ONE_INSN_PER_TB", "RISCV_CC", "ZEPHYR_BASE", "XPACK_CC_DIR"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("HFIM_HOME", str(self.home))
        self.root.mkdir(parents=True)
        monkeypatch.chdir(self.root)
        import fim.core.artifacts.adapters.simulator as sim
        monkeypatch.setattr(sim, "docker_image_id", lambda image: self.image_id)

        self.package = self.home / "simulators" / "hfim-sim-qemu" / "9.2.3"
        _exe(self.package / "bin" / "qemu-system-riscv64", "#!/bin/sh\n# qemu build 1\n")
        (self.package / "plugins").mkdir(parents=True, exist_ok=True)
        (self.package / "plugins" / "libicount.so").write_bytes(b"plugin 1")
        self.manifest = {
            "name": "hfim-sim-qemu", "version": "9.2.3", "core": ">=1.0,<2",
            "qemu_patches": ["sdhci-v4-sdma"], "runtime_default": "docker",
            "runtime": {
                "docker": {"image": "hfim-sim-qemu:9.2.3",
                           "binary": {"riscv64": "/opt/qemu/bin/qemu-system-riscv64"}},
                "native": {"root": str(self.package),
                           "binary": {"riscv64": "${root}/bin/qemu-system-riscv64"},
                           "plugins": {"icount_breakpoint": "${root}/plugins/libicount.so"}},
            },
        }
        self.write_manifest()

        self.campaigns: Dict[str, Dict[str, Any]] = {}
        self.board = copy.deepcopy(BOARD)
        self.write("board.yaml", yaml.safe_dump(self.board))
        self.write("benchmarks/app/src/main.c", "int main(void) { return 0; }\n")
        self.write("campaigns/app/app.yaml", SHARED)
        self.write("benchmarks/common/fim.c", "void fim_exit(int c) {}\n")
        if kind == "template":
            self.template = copy.deepcopy(TEMPLATE)
            _exe(self.root / "tools" / "build_all.sh", BUILD_ALL)
            self.write("tools/Dockerfile.build", "FROM debian:bookworm-slim\n")
            self.elf = "build/app/zephyr.elf"
            self.campaign("c", elf_path=self.elf, firmware_path="build/app/hss.elf",
                          sd_image_path="build/app/sd.img")
        else:
            self.template = {"template": "hfim-template-sdk", "board": "board.yaml"}
            self.sdk = self.tmp / "hfim-sdk"
            self.write_sdk()
            monkeypatch.setenv("HFIM_SDK", str(self.sdk))
            self.bin = self.tmp / "bin"
            _exe(self.bin / "riscv64-unknown-elf-gcc", "#!/bin/sh\n# gcc 13.2\n")
            monkeypatch.setenv("PATH", f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}")
            self.elf = "benchmarks/app/build/app_riscv64.elf"
            self.campaign("c")
        self.write_template()

    # -- files ---------------------------------------------------------------

    def write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def write_manifest(self) -> None:
        (self.package / "manifest.yaml").write_text(yaml.safe_dump(self.manifest))

    def write_template(self) -> None:
        self.write("hfim.yaml", yaml.safe_dump(self.template))

    def write_board(self) -> None:
        self.write("board.yaml", yaml.safe_dump(self.board))

    def write_sdk(self, version: str = "1.0.0") -> None:
        sdk = self.sdk
        (sdk / "include").mkdir(parents=True, exist_ok=True)
        (sdk / "src").mkdir(parents=True, exist_ok=True)
        (sdk / "manifest.yaml").write_text(f"name: hfim-sdk\nversion: {version}\ncore: '>=1.0,<2'\n")
        _exe(sdk / "build.sh", "#!/bin/sh\necho sdk build\n")
        (sdk / "include" / "hfim.h").write_text("void fim_exit(int);\n")
        (sdk / "src" / "fim_instrumentation.c").write_text("void fim_init(void) {}\n")

    def campaign(self, name: str = "c", **changes) -> Path:
        base = copy.deepcopy(self.campaigns.get(name) or self.campaigns.get("c") or CAMPAIGN)
        base.update(changes)
        base = {k: v for k, v in base.items() if v is not None}
        self.campaigns[name] = base
        return self.write(f"campaigns/{name}.yaml", yaml.safe_dump(base))

    def path(self, name: str = "c") -> Path:
        return self.root / "campaigns" / f"{name}.yaml"

    # -- service -------------------------------------------------------------

    def svc(self, name: str = "c"):
        return service_for(self.path(name), persist_cache=False)

    def request(self, name: str = "c", **kw) -> PlanRequest:
        return PlanRequest(self.path(name), **kw)

    def plan(self, name: str = "c", **kw):
        return self.svc(name).plan(self.request(name, **kw))

    def kinds(self, name: str = "c", **kw):
        return dict(self.plan(name, **kw).kinds())

    def keys(self, name: str = "c") -> Dict[str, str]:
        svc, req = self.svc(name), self.request(name)
        out = {"build": svc.record("build", req).key, "golden": svc.record("golden", req).key}
        try:
            out["checkpoint"] = svc.record("checkpoint", req).key
        except ValueError:
            pass
        return out

    # -- fake Toolchain and golden run ---------------------------------------

    def build(self, name: str = "c") -> None:
        sources = b"".join(p.read_bytes() for p in sorted(self.root.glob("benchmarks/**/*.c")))
        elf = self.root / self.elf
        elf.parent.mkdir(parents=True, exist_ok=True)
        elf.write_bytes(b"ELF" + sources)
        cfg = self.campaigns[name]
        for key, body in (("firmware_path", b"HSS-1"), ("sd_image_path", b"GPT-1")):
            if cfg.get(key):
                out = self.root / cfg[key]
                out.parent.mkdir(parents=True, exist_ok=True)
                if not out.exists():
                    out.write_bytes(body)
        svc, req = self.svc(name), self.request(name)
        lc = svc.loader.load(req.campaign)
        svc.store.publish_build_record(svc.outputs.build_dir(lc), svc.program.build_target(lc),
                                       svc.record("build", req))

    def measure(self, name: str = "c", checkpoint: bool = True) -> Path:
        svc, req = self.svc(name), self.request(name)
        record = svc.record("golden", req)
        try:
            ck = svc.record("checkpoint", req) if checkpoint else None
        except ValueError:
            ck = None

        def populate(d: Path) -> None:
            (d / "trace.json").write_text('{"total_instructions": 100}')
            (d / "expected_output.txt").write_text("ok\n")
            if ck is not None:
                c = d / "checkpoints" / ck.key
                c.mkdir(parents=True)
                (c / "snapshot.qcow2").write_bytes(b"QFI")
                (c / "input-record.json").write_bytes(ck.to_json())
        return svc.store.publish_golden("app", record, populate)

    def ready(self, name: str = "c") -> Path:
        self.build(name)
        return self.measure(name)

    def golden_root(self) -> Path:
        return self.root / "golden" / "app"


def fake_golden_run(args, elf_path, logger):
    """Stands in for run_golden._measure: what a golden run writes, without
    QEMU. A checkpointed campaign also gets its snapshot and metadata."""
    import yaml as _yaml
    out = Path(args.output_dir) / args.benchmark
    out.mkdir(parents=True, exist_ok=True)
    (out / "trace.json").write_text('{"total_instructions": 100, "fim_init_icount": 10}')
    (out / "expected_output.txt").write_text("ok\n")
    (out / "observable_state.json").write_text("{}")
    cfg = _yaml.safe_load(Path(args.config_path).read_text()) or {}
    if cfg.get("checkpoint") or cfg.get("checkpoint_locations"):
        (out / "snapshot.qcow2").write_bytes(b"QFI snapshot")
        (out / "checkpoints").mkdir(exist_ok=True)
        (out / "checkpoints" / "checkpoints.json").write_text('{"fim_init": {"pc": 2147484780}}')
    fake_golden_run.calls.append(str(args.config_path))
    return 0


fake_golden_run.calls = []


def tree_state(root: Path) -> Dict[str, bytes]:
    """Every file under root with its content, to prove nothing changed."""
    return {str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


__all__ = ["RealRepo", "tree_state", "CAMPAIGN"]
