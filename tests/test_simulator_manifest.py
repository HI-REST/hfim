# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Restructure step 3: simulator packages behind a manifest.

A campaign names `simulator: <name>@<version>`; core resolves the package's
manifest.yaml, checks the core range, picks docker or native, and hands the
gem5 controller in-image or in-place binary and config paths.
"""

from __future__ import annotations

import os
import textwrap

import pytest

from fim.core import simulator_manifest as sm

MANIFEST = textwrap.dedent("""
    name: hfim-sim-gem5
    version: 23.0.1
    core: ">=1.1,<2"
    backends: [gem5, gem5-ruby]
    sdk: {build_target: gem5-se}
    boards: [xuantie_c906]
    configs:
      golden: integration/configs/fim_golden.py
      inject: integration/configs/fim_inject.py
      inject_ruby: integration/configs/fim_inject_ruby.py
    runtime:
      docker:
        image: hfim-sim-gem5:23.0.1
        root: /opt/hfim-sim-gem5
        binary:
          gem5: /opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt
          gem5-ruby: /opt/hfim-sim-gem5/gem5/build/RISCV_MESI_Two_Level/gem5.opt
      native:
        install: install.sh
        root: ${HFIM_SIM_GEM5}
        binary:
          gem5: ${HFIM_SIM_GEM5}/gem5/build/RISCV/gem5.opt
          gem5-ruby: ${HFIM_SIM_GEM5}/gem5/build/RISCV_MESI_Two_Level/gem5.opt
    env:
      LD_LIBRARY_PATH: ${root}/gem5/ext/dramsim3/DRAMsim3
    firmware: []
""")


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    (tmp_path / "manifest.yaml").write_text(MANIFEST)
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    return tmp_path


def test_parse_ref():
    assert sm.parse_ref("hfim-sim-gem5@23.0.1") == ("hfim-sim-gem5", "23.0.1")
    assert sm.parse_ref("hfim-sim-qemu") == ("hfim-sim-qemu", None)
    with pytest.raises(sm.SimulatorManifestError):
        sm.parse_ref("Bad Name")


# -- short names ---------------------------------------------------------------

@pytest.mark.parametrize("kind, written, full", [
    ("simulator", "ovp", "hfim-sim-ovp"),
    ("simulator", "hfim-sim-ovp", "hfim-sim-ovp"),
    ("simulator", "qemu-xuantie", "hfim-sim-qemu-xuantie"),
    ("simulator", "OVP", "hfim-sim-ovp"),
    ("simulator", "HFIM-Sim-Gem5", "hfim-sim-gem5"),
    ("probe", "openocd", "hfim-probe-openocd"),
    ("probe", "openocd-esp32", "hfim-probe-openocd-esp32"),
    ("probe", "hfim-probe-openocd", "hfim-probe-openocd"),
    ("template", "nezha-c906-qemu", "hfim-template-nezha-c906-qemu"),
    ("sdk", "sdk", "hfim-sdk"),
    ("sdk", "hfim-sdk", "hfim-sdk"),
])
def test_canonical_name_adds_the_kind_prefix_once(kind, written, full):
    assert sm.canonical_name(kind, written) == full
    assert sm.canonical_name(kind, full) == full


def test_a_name_that_starts_with_hfim_is_never_given_a_second_prefix():
    # Every pin written before short names starts with hfim-, so it keeps
    # its meaning, even one of another kind or one hfim does not know.
    assert sm.canonical_name("simulator", "hfim-other") == "hfim-other"
    assert sm.canonical_name("probe", "hfim-sim-qemu") == "hfim-sim-qemu"


@pytest.mark.parametrize("written", ["ovp@0.6.9", "hfim-sim-ovp@0.6.9", "OVP@0.6.9",
                                     " ovp@0.6.9 "])
def test_short_and_full_simulator_refs_are_the_same_package(written):
    assert sm.parse_package_ref(written) == ("hfim-sim-ovp", "0.6.9")


def test_a_ref_without_a_version_means_any_version_short_or_full():
    assert sm.parse_package_ref("ovp") == ("hfim-sim-ovp", None)
    assert sm.parse_package_ref("hfim-sim-ovp") == ("hfim-sim-ovp", None)
    assert sm.parse_package_ref("openocd", "probe") == ("hfim-probe-openocd", None)


def test_probe_refs_keep_a_vendor_version_as_written():
    want = ("hfim-probe-openocd-esp32", "0.12.0-esp32-20260831")
    assert sm.parse_package_ref("openocd-esp32@0.12.0-esp32-20260831", "probe") == want
    assert sm.parse_package_ref("hfim-probe-openocd-esp32@0.12.0-esp32-20260831",
                                "probe") == want
    # Only the name is lower-cased; a version is a tag, and tags are exact.
    assert sm.parse_package_ref("Fake@1.0.0-RC1", "probe") == ("hfim-probe-fake", "1.0.0-RC1")


@pytest.mark.parametrize("written", ["acme/ovp", "acme/ovp@0.6.9", "hi-rest/ovp",
                                     "github:acme/my-sim", "github:acme/my-sim@1.0.0",
                                     "gitlab:x/y"])
def test_owner_and_source_names_are_refused_with_what_to_do(written):
    with pytest.raises(sm.SimulatorManifestError) as e:
        sm.parse_package_ref(written)
    text = str(e.value)
    assert "come in a later release" in text
    assert "--path <checkout>" in text and "HFIM_PACKAGE_ORG" in text
    with pytest.raises(sm.SimulatorManifestError, match="probe reference .*later release"):
        sm.parse_package_ref(written, "probe")


@pytest.mark.parametrize("written", ["Bad Name", "", "@1.0", "ovp@", "ovp@v1.0", "-ovp"])
def test_a_ref_that_is_not_a_name_is_still_refused(written):
    with pytest.raises(sm.SimulatorManifestError, match="is not <name>"):
        sm.parse_package_ref(written)


def test_canonical_ref_compares_pins_by_package():
    assert sm.canonical_ref("gem5@23.0.1") == "hfim-sim-gem5@23.0.1"
    assert sm.canonical_ref("hfim-sim-gem5@23.0.1") == "hfim-sim-gem5@23.0.1"
    assert sm.canonical_ref("qemu") == "hfim-sim-qemu"
    assert sm.canonical_ref("openocd@0.12.0", "probe") == "hfim-probe-openocd@0.12.0"
    assert sm.canonical_ref(None) is None
    assert sm.canonical_ref("acme/ovp") == "acme/ovp"      # unparsable: as given


def test_install_hints_keep_the_full_name():
    assert sm.install_command(*sm.parse_package_ref("ovp@0.6.9")) == \
        "hfim sim install hfim-sim-ovp@0.6.9"


def test_a_short_pin_resolves_the_same_manifest_as_the_full_one(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for v in ("23.0.1", "23.0.10"):
        d = home / "simulators" / "hfim-sim-gem5" / v
        d.mkdir(parents=True)
        (d / "manifest.yaml").write_text(MANIFEST.replace("version: 23.0.1", f"version: {v}"))
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    for short, full in (("gem5@23.0.1", "hfim-sim-gem5@23.0.1"), ("gem5", "hfim-sim-gem5")):
        a = sm.resolve_simulator({"simulator": short}, "1.1.0rc1")
        b = sm.resolve_simulator({"simulator": full}, "1.1.0rc1")
        assert (a.name, a.version, a.manifest_path) == (b.name, b.version, b.manifest_path)
    assert a.name == "hfim-sim-gem5" and a.version == "23.0.10"
    # find_manifest takes a short name too, from a caller that did not resolve it
    assert sm.find_manifest("gem5", "23.0.1") == sm.find_manifest("hfim-sim-gem5", "23.0.1")
    with pytest.raises(sm.SimulatorManifestError, match="hfim sim install hfim-sim-gem5@9.9"):
        sm.resolve_simulator({"simulator": "gem5@9.9"}, "1.1.0rc1")
    with pytest.raises(sm.SimulatorManifestError, match="later release"):
        sm.resolve_simulator({"simulator": "acme/gem5@23.0.1"}, "1.1.0rc1")


def test_a_short_native_pin_reads_the_same_root_variable(pkg, monkeypatch):
    monkeypatch.setenv("HFIM_SIM_GEM5", str(pkg))
    assert sm.resolve_simulator({"simulator": "gem5"}, "1.1.0rc1").root == str(pkg)


def test_a_short_probe_pin_resolves_the_installed_probe(tmp_path, monkeypatch):
    entry = tmp_path / "home" / "probes" / "hfim-probe-openocd" / "0.12.0"
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(
        "name: hfim-probe-openocd\nversion: 0.12.0\ncore: '>=1.0,<9'\n"
        "server: {command: openocd}\n")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HFIM_PROBE_OPENOCD", raising=False)
    for ref in ("openocd", "openocd@0.12.0", "hfim-probe-openocd@0.12.0"):
        data, root = sm.resolve_probe({"probe": ref}, "1.15.0")
        assert data["name"] == "hfim-probe-openocd" and root == str(entry)


def test_new_manifest_metadata_keys_are_accepted_and_change_nothing(pkg):
    plain = sm.resolve_simulator({"simulator": "gem5@23.0.1", "simulator_manifest": str(pkg)},
                                 "1.1.0rc1")
    (pkg / "manifest.yaml").write_text(MANIFEST + textwrap.dedent("""
        schema: 1
        kind: simulator
        license: MIT
        homepage: https://example.org/hfim-sim-gem5
        maintainers: [HI-REST]
        protocol: {gem5: 1}
    """))
    more = sm.resolve_simulator({"simulator": "gem5@23.0.1", "simulator_manifest": str(pkg)},
                                "1.1.0rc1")
    for attr in ("name", "version", "form", "image", "binaries", "configs", "env",
                 "backends", "sdk", "boards"):
        assert getattr(more, attr) == getattr(plain, attr), attr
    assert more.raw["license"] == "MIT" and more.raw["kind"] == "simulator"


@pytest.mark.parametrize("data, want", [
    ({}, 1), (None, 1), ({"protocol": 5}, 5), ({"protocol": "5"}, 5),
    ({"protocol": {"ovp": 5}}, 5), ({"protocol": {"gem5": 2}}, 1),
])
def test_package_protocol_reads_the_integer_and_the_per_backend_map(data, want):
    assert sm.package_protocol(data, "ovp") == want


def test_a_protocol_that_is_not_a_number_is_refused():
    with pytest.raises(sm.SimulatorManifestError, match="not a number"):
        sm.package_protocol({"protocol": {"ovp": "five"}}, "ovp")


@pytest.mark.parametrize("spec, ver, want", [
    (">=1.1,<2", "1.1.0rc1", True), (">=1.1,<2", "1.0.9", False),
    (">=1.1,<2", "2.0", False), ("==1.1", "1.1", True), (">1.1", "1.1.5", True),
])
def test_core_range(spec, ver, want):
    assert sm.core_in_range(spec, ver) is want


def test_docker_form_resolves_in_image_paths(pkg):
    r = sm.resolve_simulator({"simulator": "hfim-sim-gem5@23.0.1",
                              "simulator_manifest": str(pkg)}, "1.1.0rc1")
    assert r.form == "docker" and r.image == "hfim-sim-gem5:23.0.1"
    assert r.binary("gem5-ruby").endswith("RISCV_MESI_Two_Level/gem5.opt")
    assert r.config("inject_ruby") == "/opt/hfim-sim-gem5/integration/configs/fim_inject_ruby.py"
    assert r.env["LD_LIBRARY_PATH"] == "/opt/hfim-sim-gem5/gem5/ext/dramsim3/DRAMsim3"


def test_native_form_uses_install_root(pkg, monkeypatch):
    monkeypatch.setenv("HFIM_SIM_GEM5", str(pkg))
    r = sm.resolve_simulator({"simulator": "hfim-sim-gem5"}, "1.1.0rc1")
    assert r.form == "native" and r.image is None
    assert r.binary("gem5") == f"{pkg}/gem5/build/RISCV/gem5.opt"
    assert r.config("golden") == f"{pkg}/integration/configs/fim_golden.py"
    assert r.env["LD_LIBRARY_PATH"] == f"{pkg}/gem5/ext/dramsim3/DRAMsim3"


def test_registry_lookup_and_latest(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for v in ("23.0.1", "23.0.10"):
        d = home / "simulators" / "hfim-sim-gem5" / v
        d.mkdir(parents=True)
        (d / "manifest.yaml").write_text(MANIFEST.replace("version: 23.0.1", f"version: {v}"))
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    r = sm.resolve_simulator({"simulator": "hfim-sim-gem5"}, "1.1.0rc1")
    assert r.version == "23.0.10"      # numeric, not lexical
    r = sm.resolve_simulator({"simulator": "hfim-sim-gem5@23.0.1"}, "1.1.0rc1")
    assert r.version == "23.0.1"


def test_refusals(pkg, monkeypatch):
    with pytest.raises(sm.SimulatorManifestError, match="requires hfim "):
        sm.resolve_simulator({"simulator": "hfim-sim-gem5", "simulator_manifest": str(pkg)}, "0.9")
    with pytest.raises(sm.SimulatorManifestError, match="!= requested"):
        sm.resolve_simulator({"simulator": "hfim-sim-gem5@9.9", "simulator_manifest": str(pkg)}, "1.1")
    monkeypatch.setenv("HFIM_RUNTIME", "cloud")
    with pytest.raises(sm.SimulatorManifestError, match="docker or native"):
        sm.resolve_simulator({"simulator": "hfim-sim-gem5", "simulator_manifest": str(pkg)}, "1.1")
    monkeypatch.delenv("HFIM_RUNTIME")
    with pytest.raises(sm.SimulatorManifestError, match="not installed"):
        sm.resolve_simulator({"simulator": "hfim-sim-nope"}, "1.1")
    assert sm.resolve_simulator({}, "1.1") is None


def test_gem5_controller_package_image_mode(pkg, tmp_path):
    from fim.core.gem5_controller import GEM5Controller, MODE_DOCKER_IMAGE
    r = sm.resolve_simulator({"simulator": "hfim-sim-gem5", "simulator_manifest": str(pkg)}, "1.1")
    c = GEM5Controller(gem5_binary=r.binary("gem5"), golden_config=r.config("golden"),
                       inject_config=r.config("inject"), docker_image=r.image, docker_env=r.env)
    assert c.execution_mode == MODE_DOCKER_IMAGE
    out = tmp_path / "out"
    cmd = c._build_docker_image_cmd(r.config("inject"), str(out), ["--cmd=/x/bench.elf"],
                                    {"/x": "/x"})
    assert cmd[:3] == ["docker", "run", "--rm"]
    assert "hfim-sim-gem5:23.0.1" in cmd
    assert cmd[cmd.index("hfim-sim-gem5:23.0.1") + 1].endswith("RISCV/gem5.opt")
    assert "-e" in cmd and any(a.startswith("LD_LIBRARY_PATH=/opt/hfim-sim-gem5") for a in cmd)
    # in-image config dir is NOT mounted from the host
    assert not any(a.startswith("/opt/hfim-sim-gem5") and ":" in a for a in cmd)


def test_gem5_simulator_setup_takes_the_manifest(pkg, monkeypatch):
    from fim.core.gem5_simulator import Gem5SimulatorController
    sim = Gem5SimulatorController()
    sim.setup({"simulator": "hfim-sim-gem5@23.0.1", "simulator_manifest": str(pkg),
               "simulator_backend": "gem5-ruby", "fault_target": "ruby_tbe",
               "elf_path": "/nonexistent.elf", "output_dir": str(pkg / "out")})
    assert sim._simulator.form == "docker"
    assert sim._gem5.inject_config.endswith("fim_inject_ruby.py")
    assert sim._gem5.gem5_binary.endswith("RISCV_MESI_Two_Level/gem5.opt")
    assert sim._gem5.num_cpus == 1


def test_find_package_source_orders_env_registry_sibling(tmp_path, monkeypatch):
    core = tmp_path / "core"; (core / "fim" / "core").mkdir(parents=True)
    sib = tmp_path / "hfim-sim-gem5"; (sib / "integration").mkdir(parents=True)
    (sib / "manifest.yaml").write_text(MANIFEST)
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "nohome"))
    assert sm.find_package_source(core_root=str(core)) == sib
    env_root = tmp_path / "native"; (env_root / "integration").mkdir(parents=True)
    (env_root / "manifest.yaml").write_text(MANIFEST)
    monkeypatch.setenv("HFIM_SIM_GEM5", str(env_root))
    assert sm.find_package_source(core_root=str(core)) == env_root
    monkeypatch.setenv("HFIM_SIM_GEM5", str(tmp_path / "missing"))
    far = tmp_path / "other" / "core"; far.mkdir(parents=True)   # no sibling package
    assert sm.find_package_source(core_root=str(far)) is None


class TestSdkResolution:
    """The SDK compiles a benchmark, and a template pins the version it
    was written against, because fim_init and fim_exit are defined there:
    the same source built against a later contract is a different program.
    """

    def _sdk(self, root, version):
        d = root / "hfim-sdk"
        (d).mkdir()
        (d / "build.sh").write_text("#!/bin/sh\n")
        (d / "manifest.yaml").write_text(f"name: hfim-sdk\nversion: {version}\n")
        return d

    def test_found_beside_the_campaign(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_SDK", raising=False)
        monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty-home"))
        sdk = self._sdk(tmp_path, "1.0.0")
        work = tmp_path / "my-campaigns"
        work.mkdir()
        assert sm.find_sdk(start=work) == sdk

    def test_newer_satisfies_the_pin(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_SDK", raising=False)
        monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty-home"))
        sdk = self._sdk(tmp_path, "1.4.0")
        assert sm.find_sdk("1.0", start=tmp_path) == sdk

    def test_older_does_not(self, tmp_path, monkeypatch):
        """The point of the pin: refuse, rather than build against a
        contract the campaign was never written for."""
        monkeypatch.delenv("HFIM_SDK", raising=False)
        monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty-home"))
        self._sdk(tmp_path, "1.0.0")
        assert sm.find_sdk("2.0", start=tmp_path) is None

    def test_a_directory_without_the_build_script_is_not_an_sdk(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_SDK", raising=False)
        monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty-home"))
        d = tmp_path / "hfim-sdk"
        d.mkdir()
        (d / "manifest.yaml").write_text("name: hfim-sdk\nversion: 1.0.0\n")
        assert sm.find_sdk(start=tmp_path) is None

    def test_version_is_read_without_the_simulator_schema(self, tmp_path):
        """load_manifest demands runtime forms and binaries. The SDK is a
        compiler and has none, so reading its version must not go through it."""
        d = self._sdk(tmp_path, "1.2.3")
        assert sm._sdk_version(d / "manifest.yaml") == "1.2.3"
        with pytest.raises(sm.SimulatorManifestError):
            sm.load_manifest(d / "manifest.yaml")


class TestGemFiveRootScript:
    """scripts/hfim-sim-gem5-root.sh is what a gate calls. Gates that
    assert on injector C++ pass the version they were written against,
    so an older package must be refused rather than silently tested.
    """

    SCRIPT = "scripts/hfim-sim-gem5-root.sh"

    def _pkg(self, root, version):
        d = root / "hfim-sim-gem5"
        (d / "integration").mkdir(parents=True)
        (d / "manifest.yaml").write_text(
            f"name: hfim-sim-gem5\nversion: {version}\ncore: \">=1.1,<2\"\n")
        return d

    def _run(self, tmp_path, require=None, env=None):
        import subprocess
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        e = dict(os.environ)
        e["HFIM_SIM_GEM5"] = str(tmp_path / "hfim-sim-gem5")
        e["HFIM_HOME"] = str(tmp_path / "empty-home")
        e.update(env or {})
        return subprocess.run(
            ["bash", str(root / self.SCRIPT)] + ([require] if require else []),
            capture_output=True, text=True, env=e)

    def test_no_requirement_accepts_any(self, tmp_path):
        pkg = self._pkg(tmp_path, "23.0.1")
        out = self._run(tmp_path)
        assert out.returncode == 0
        assert out.stdout.strip() == str(pkg)

    def test_equal_version_passes(self, tmp_path):
        self._pkg(tmp_path, "23.0.2")
        assert self._run(tmp_path, "23.0.2").returncode == 0

    def test_newer_package_passes(self, tmp_path):
        self._pkg(tmp_path, "23.1.0")
        assert self._run(tmp_path, "23.0.2").returncode == 0

    def test_older_package_is_refused(self, tmp_path):
        """The regression this exists for: 23.0.1 read a virtual address as
        if it were physical, so a gate green against it is not the claim."""
        self._pkg(tmp_path, "23.0.1")
        out = self._run(tmp_path, "23.0.2")
        assert out.returncode == 2
        assert "older than" in out.stderr

    def test_refusal_is_distinguishable_from_absence(self, tmp_path):
        self._pkg(tmp_path, "23.0.1")
        too_old = self._run(tmp_path, "23.0.2").stderr
        missing = self._run(tmp_path, "23.0.2",
                            env={"HFIM_SIM_GEM5": str(tmp_path / "nope")}).stderr
        assert "older than" in too_old
        assert "is not an hfim-sim-gem5 package" in missing

    def test_an_export_naming_nothing_does_not_fall_through(self, tmp_path):
        """A stray sibling checkout must not stand in for what the caller
        explicitly asked for: that is how a gate ends up testing C++ nobody
        chose."""
        self._pkg(tmp_path, "23.0.2")
        out = self._run(tmp_path, "23.0.2",
                        env={"HFIM_SIM_GEM5": str(tmp_path / "typo")})
        assert out.returncode == 2
        assert str(tmp_path / "hfim-sim-gem5") not in out.stdout


# ---------------------------------------------------------------------------
# The QEMU half of the same contract.
#
# Everything above this line had a gem5 counterpart and no QEMU one, which is
# exactly how QEMU came to resolve its binary from a checked-in toolchains.json
# holding one developer's Homebrew paths while `simulator: hfim-sim-qemu@9.2.2`
# sat in every campaign config being quietly ignored. `hfim doctor` printed the
# simulator, the config parsed, these tests passed: every visible signal said
# the manifest was wired up, because the only thing never exercised was running
# QEMU through it.
# ---------------------------------------------------------------------------

QEMU_MANIFEST = textwrap.dedent("""
    name: hfim-sim-qemu
    version: 9.2.2
    core: ">=1.1,<2"
    backends: [qemu]
    sdk: {build_target: qemu-bare}
    boards: []
    archs:
      riscv64: {machine: virt, cpu: rv64}
      aarch64: {machine: virt, cpu: cortex-a57}
    runtime:
      docker:
        image: hfim-sim-qemu:9.2.2
        root: /opt/qemu
        binary:
          riscv64: /opt/qemu/bin/qemu-system-riscv64
          aarch64: /opt/qemu/bin/qemu-system-aarch64
        gdb: /usr/bin/gdb-multiarch
        plugins:
          icount_breakpoint: /opt/qemu/lib/libicount_breakpoint.so
      native:
        install: install.sh
        root: ${HFIM_SIM_QEMU}
        binary:
          riscv64: ${HFIM_SIM_QEMU}/bin/qemu-system-riscv64
          aarch64: ${HFIM_SIM_QEMU}/bin/qemu-system-aarch64
        gdb: gdb-multiarch
        plugins:
          icount_breakpoint: ${HFIM_SIM_QEMU}/lib/libicount_breakpoint.so
    env: {}
    firmware: []
""")


@pytest.fixture
def qemu_pkg(tmp_path, monkeypatch):
    (tmp_path / "manifest.yaml").write_text(QEMU_MANIFEST)
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    return tmp_path


def _resolve_qemu(pkg_dir, runtime=None):
    cfg = {"simulator": "hfim-sim-qemu", "simulator_manifest": str(pkg_dir)}
    return sm.resolve_simulator(cfg, "1.1", runtime=runtime)


class TestQemuManifestResolution:
    def test_docker_form_gives_in_image_paths(self, qemu_pkg):
        r = _resolve_qemu(qemu_pkg, runtime="docker")
        assert r.form == "docker"
        assert r.image == "hfim-sim-qemu:9.2.2"
        # Keyed by ARCH, not by a backend name: this is what run_golden and
        # base_campaign pass (self._arch_name), so a mismatch here is a
        # silent fallback to the old hardcoded path at runtime.
        assert r.binary("riscv64") == "/opt/qemu/bin/qemu-system-riscv64"
        assert r.gdb == "/usr/bin/gdb-multiarch"
        assert r.plugins["icount_breakpoint"] == "/opt/qemu/lib/libicount_breakpoint.so"

    def test_native_form_substitutes_the_install_root(self, qemu_pkg, monkeypatch):
        monkeypatch.setenv("HFIM_SIM_QEMU", "/opt/hfim-sim-qemu")
        r = _resolve_qemu(qemu_pkg, runtime="native")
        assert r.form == "native"
        assert r.image is None
        assert r.binary("riscv64") == "/opt/hfim-sim-qemu/bin/qemu-system-riscv64"
        assert r.plugins["icount_breakpoint"] == "/opt/hfim-sim-qemu/lib/libicount_breakpoint.so"


class TestQemuControllerDockerMode:
    """QEMUController's docker form, the counterpart of
    test_gem5_controller_package_image_mode."""

    def _controller(self, qemu_pkg, tmp_path, **kw):
        from fim.core.qemu_controller import QEMUController
        elf = tmp_path / "bench.elf"
        elf.write_bytes(b"\x7fELF" + b"\0" * 60)
        r = _resolve_qemu(qemu_pkg, runtime="docker")
        return QEMUController(
            elf_path=str(elf), qemu_binary=r.binary("riscv64"),
            gdb_port=1234, qmp_port=4444,
            docker_image=r.image, docker_env=r.env, **kw), r, elf

    def test_in_image_binary_is_not_checked_against_the_host(self, qemu_pkg, tmp_path):
        """The native path validates qemu_binary with os.path.isfile. Under
        docker that path lives in the image, not here, so the same check
        would reject every correctly-configured run."""
        c, r, _ = self._controller(qemu_pkg, tmp_path)
        assert c.qemu_binary == "/opt/qemu/bin/qemu-system-riscv64"
        assert not os.path.exists(c.qemu_binary)

    def test_command_runs_the_binary_inside_the_image(self, qemu_pkg, tmp_path):
        c, _, elf = self._controller(qemu_pkg, tmp_path)
        cmd = c._build_docker_cmd(c._build_qemu_command())
        assert cmd[:3] == ["docker", "run", "--rm"]
        assert "hfim-sim-qemu:9.2.2" in cmd
        # the image name is followed by the in-image qemu binary
        assert cmd[cmd.index("hfim-sim-qemu:9.2.2") + 1].endswith("qemu-system-riscv64")

    def test_gdb_and_qmp_ports_are_published(self, qemu_pkg, tmp_path):
        """Unlike gem5's run-once-and-exit, QEMU is a long-lived process the
        debugger attaches to. Without -p, the container's GDB and QMP ports
        are unreachable and every campaign hangs on connect."""
        c, _, _ = self._controller(qemu_pkg, tmp_path)
        cmd = c._build_docker_cmd(c._build_qemu_command())
        assert "-p" in cmd
        published = {cmd[i + 1] for i, a in enumerate(cmd) if a == "-p"}
        assert "1234:1234" in published
        assert "4444:4444" in published

    def test_qmp_binds_a_reachable_address_in_docker(self, qemu_pkg, tmp_path):
        """127.0.0.1 inside a container is the container's own loopback: the
        published port would connect to nothing."""
        c, _, _ = self._controller(qemu_pkg, tmp_path)
        cmd = c._build_qemu_command()
        qmp = cmd[cmd.index("-qmp") + 1]
        assert qmp.startswith("tcp:0.0.0.0:4444")

    def test_native_mode_keeps_loopback_and_no_docker(self, tmp_path):
        """The server runs native; this is the path that must not change."""
        from fim.core.qemu_controller import QEMUController
        elf = tmp_path / "bench.elf"
        elf.write_bytes(b"\x7fELF" + b"\0" * 60)
        fake_qemu = tmp_path / "qemu-system-riscv64"
        fake_qemu.write_text("#!/bin/sh\n")
        c = QEMUController(elf_path=str(elf), qemu_binary=str(fake_qemu),
                           gdb_port=1234, qmp_port=4444)
        assert c.docker_image is None
        cmd = c._build_qemu_command()
        assert cmd[0] == str(fake_qemu)
        assert any(a.startswith("tcp:127.0.0.1:") for a in cmd)

    def test_host_files_a_run_touches_are_mounted(self, qemu_pkg, tmp_path):
        """The ELF is a host file named on the command line; without a mount
        the container gets a path that resolves to nothing inside it."""
        c, _, elf = self._controller(qemu_pkg, tmp_path)
        cmd = c._build_docker_cmd(c._build_qemu_command())
        mounts = {cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"}
        assert f"{elf.resolve()}:{elf.resolve()}" in mounts
        # the in-image binary is NOT mounted from the host
        assert not any(m.startswith("/opt/qemu") for m in mounts)


class TestQemuManifestArchAndGdb:
    """The three launch details a docker-form package must still get right.

    Each of these was found by running the quickstart, not by a test: the
    manifest held the correct value and the code read a different one.
    """

    def test_archs_reaches_the_caller(self, qemu_pkg):
        """toolchains.json names cpu c906fdv, a XuanTie model an upstream
        QEMU build does not carry; the package says rv64 and is right.
        QEMU exits with `unable to find CPU model` if this is ignored."""
        r = _resolve_qemu(qemu_pkg, runtime="docker")
        assert r.archs["riscv64"]["cpu"] == "rv64"
        assert r.archs["riscv64"]["machine"] == "virt"

    def test_a_manifest_without_archs_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_RUNTIME", raising=False)
        (tmp_path / "manifest.yaml").write_text(
            QEMU_MANIFEST.replace("archs:", "unused_key:")
            if "archs:" in QEMU_MANIFEST else QEMU_MANIFEST)
        r = sm.resolve_simulator(
            {"simulator": "hfim-sim-qemu", "simulator_manifest": str(tmp_path)},
            "1.1", runtime="docker")
        assert r.archs == {} or "riscv64" in r.archs

    def test_plugin_output_directory_is_mounted(self, qemu_pkg, tmp_path):
        """The icount plugin writes a file the golden run reads back on the
        host afterwards. Its directory must be mounted, and it must be the
        DIRECTORY: bind-mounting the not-yet-created file makes docker
        create a directory in its place."""
        from fim.core.qemu_controller import QEMUController
        elf = tmp_path / "bench.elf"
        elf.write_bytes(b"\x7fELF" + b"\0" * 60)
        outdir = tmp_path / "golden" / "fibonacci"
        outdir.mkdir(parents=True)
        r = _resolve_qemu(qemu_pkg, runtime="docker")
        c = QEMUController(
            elf_path=str(elf), qemu_binary=r.binary("riscv64"),
            gdb_port=1234, qmp_port=4444,
            docker_image=r.image, docker_env=r.env,
            plugin_path=r.plugins["icount_breakpoint"],
            plugin_args=f"output={outdir / 'icount.json'},fim_init_addr=0x80000034",
        )
        cmd = c._build_docker_cmd(c._build_qemu_command())
        mounts = {cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"}
        assert f"{outdir}:{outdir}" in mounts
        # the hex arg is not a path and must not become a mount
        assert not any("0x80000034" in m for m in mounts)


class TestGdbDockerForm:
    """GDB runs in the package's image too, so a docker-form campaign
    needs nothing installed on the host. It still attaches over TCP:
    QEMU publishes its port, and this container reaches back to it."""

    def _gdb(self, tmp_path, **kw):
        from fim.core.gdb_controller import GDBController
        return GDBController(gdb_binary="/usr/bin/gdb-multiarch",
                             host="localhost", port=1234, **kw)

    def test_native_spawns_gdb_directly(self, tmp_path):
        g = self._gdb(tmp_path)
        assert g._gdb_command()[0] == "/usr/bin/gdb-multiarch"
        assert g.host == "localhost"

    def test_docker_runs_gdb_in_the_image(self, tmp_path):
        elf = tmp_path / "b.elf"
        elf.write_bytes(b"\x7fELF")
        g = self._gdb(tmp_path, docker_image="hfim-sim-qemu:9.2.2",
                      docker_mounts=[str(elf)])
        cmd = g._gdb_command()
        assert cmd[:3] == ["docker", "run", "--rm"]
        assert "hfim-sim-qemu:9.2.2" in cmd
        assert cmd[cmd.index("hfim-sim-qemu:9.2.2") + 1] == "/usr/bin/gdb-multiarch"
        # the ELF whose symbols gdb reads must be visible inside
        assert f"{elf}:{elf}" in {cmd[i + 1] for i, a in enumerate(cmd) if a == "-v"}

    def test_each_spawn_names_its_container(self, tmp_path):
        """A named container can be killed through the daemon after its
        client is gone; a reconnect is a new container, so a new name."""
        g = self._gdb(tmp_path, docker_image="hfim-sim-qemu:9.2.2")
        first, second = g._gdb_command(), g._gdb_command()
        name = first[first.index("--name") + 1]
        assert name.startswith("hfim-gdb-")
        assert name != second[second.index("--name") + 1]
        assert g._container_name == second[second.index("--name") + 1]

    def test_localhost_is_rewritten_for_the_container(self, tmp_path):
        """127.0.0.1 inside the gdb container is its own loopback; QEMU is
        published on the host, so the target has to be named accordingly."""
        g = self._gdb(tmp_path, docker_image="hfim-sim-qemu:9.2.2")
        assert g.host == "host.docker.internal"
        assert "--add-host" in g._gdb_command()

    def test_an_explicit_host_is_left_alone(self, tmp_path):
        from fim.core.gdb_controller import GDBController
        g = GDBController(gdb_binary="/usr/bin/gdb-multiarch", host="192.0.2.5",
                          port=1234, docker_image="hfim-sim-qemu:9.2.2")
        assert g.host == "192.0.2.5"


class TestHostToolsUnderDocker:
    """The two host binaries the campaign layer shells out to. Both were
    resolved from toolchains.json, which names paths on this machine, so
    under the docker form they pointed at binaries that were not here."""

    def test_objdump_runs_in_the_image(self, tmp_path):
        """target_registers: auto disassembles the ELF. The package ships
        the cross-target objdump; the host may have none."""
        from fim.campaigns.register_campaign import extract_used_registers
        elf = tmp_path / "b.elf"
        elf.write_bytes(b"\x7fELF")
        calls = {}

        def fake_run(argv, **kw):
            calls["argv"] = argv
            class R:
                stdout = "  addi\ta0,a1,1\n  ld\tt0,0(sp)\n"
                stderr = ""
            return R()

        import fim.campaigns.register_campaign as rc
        orig, rc.subprocess.run = rc.subprocess.run, fake_run
        try:
            regs = extract_used_registers(
                str(elf), "/usr/bin/riscv64-unknown-elf-objdump",
                docker_image="hfim-sim-qemu:9.2.2")
        finally:
            rc.subprocess.run = orig

        argv = calls["argv"]
        assert argv[:3] == ["docker", "run", "--rm"]
        assert "hfim-sim-qemu:9.2.2" in argv
        assert argv[argv.index("hfim-sim-qemu:9.2.2") + 1].endswith("objdump")
        # the ELF it disassembles has to be visible inside
        assert f"{elf}:{elf}" in {argv[i + 1] for i, a in enumerate(argv) if a == "-v"}
        assert set(regs) >= {"a0", "a1"}

    def test_objdump_native_is_a_plain_call(self, tmp_path):
        from fim.campaigns.register_campaign import extract_used_registers
        elf = tmp_path / "b.elf"
        elf.write_bytes(b"\x7fELF")
        calls = {}

        def fake_run(argv, **kw):
            calls["argv"] = argv
            class R:
                stdout = "  addi\ta0,a1,1\n"
                stderr = ""
            return R()

        import fim.campaigns.register_campaign as rc
        orig, rc.subprocess.run = rc.subprocess.run, fake_run
        try:
            extract_used_registers(str(elf), "/usr/bin/objdump")
        finally:
            rc.subprocess.run = orig
        assert calls["argv"][0] == "/usr/bin/objdump"
        assert "docker" not in calls["argv"]

    def test_qemu_img_creates_the_qcow2_in_the_image(self, tmp_path):
        """Checkpoint campaigns need a qcow2, and qemu-img lives with the
        qemu binary -- inside the image under the docker form."""
        from fim.core.qemu_controller import QEMUController
        calls = {}

        def fake_run(argv, **kw):
            calls["argv"] = argv
            class R:
                returncode = 0
                stderr = ""
            return R()

        import fim.core.qemu_controller as qc
        orig, qc.subprocess.run = qc.subprocess.run, fake_run
        try:
            QEMUController.create_snapshot_file(
                path=str(tmp_path / "snap" / "snapshot.qcow2"), size="64M",
                qemu_img_binary="/opt/qemu/bin/qemu-img",
                docker_image="hfim-sim-qemu:9.2.2")
        finally:
            qc.subprocess.run = orig

        argv = calls["argv"]
        assert argv[:3] == ["docker", "run", "--rm"]
        # the qcow2's DIRECTORY is mounted: the file does not exist yet
        assert f"{tmp_path / 'snap'}:{tmp_path / 'snap'}" in \
            {argv[i + 1] for i, a in enumerate(argv) if a == "-v"}
        assert argv[-4:] == ["create", "-f", "qcow2", str(tmp_path / "snap" / "snapshot.qcow2")] or \
            "qcow2" in argv


class TestSingleFormManifest:
    """A server install ships the native form alone. Defaulting that to
    docker asks a machine with no image for one it does not need."""

    def _pkg(self, tmp_path, body):
        (tmp_path / "manifest.yaml").write_text(textwrap.dedent(body))
        return {"simulator": "hfim-sim-qemu", "simulator_manifest": str(tmp_path)}

    NATIVE_ONLY = """
        name: hfim-sim-qemu
        version: 9.2.2
        core: ">=1.1,<2"
        backends: [qemu]
        sdk: {build_target: qemu-bare}
        boards: []
        runtime:
          native:
            root: /opt/q
            binary: {riscv64: /opt/q/bin/qemu-system-riscv64}
        env: {}
        firmware: []
    """

    def test_only_form_is_the_one_used(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_RUNTIME", raising=False)
        monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
        r = sm.resolve_simulator(self._pkg(tmp_path, self.NATIVE_ONLY), "1.1")
        assert r.form == "native"
        assert r.binary("riscv64") == "/opt/q/bin/qemu-system-riscv64"

    def test_runtime_default_is_honoured(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_RUNTIME", raising=False)
        monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
        body = self.NATIVE_ONLY.replace(
            "        runtime:\n", "        runtime_default: native\n        runtime:\n")
        assert sm.resolve_simulator(self._pkg(tmp_path, body), "1.1").form == "native"

    def test_an_explicit_request_still_wins(self, tmp_path, monkeypatch):
        """Asking for a form the package lacks must say so, not silently
        fall back to the one it has."""
        monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
        monkeypatch.setenv("HFIM_RUNTIME", "docker")
        with pytest.raises(sm.SimulatorManifestError, match="no 'docker' runtime form"):
            sm.resolve_simulator(self._pkg(tmp_path, self.NATIVE_ONLY), "1.1")


class TestDockerOnlyOnANativeMachine:
    """A Server sets HFIM_RUNTIME=native for every account. A package that
    ships only a docker form has no native form to run there, so the
    machine's preference passes to the next rule instead of refusing."""

    DOCKER_ONLY = """
        name: hfim-sim-acme
        version: 0.1.0
        core: ">=1.1,<2"
        backends: [rtl]
        runtime:
          docker:
            image: hfim-sim-acme:0.1.0
            root: /opt/acme
            binary: {riscv32: /opt/acme/bin/sim}
        env: {}
        firmware: []
    """

    def _cfg(self, tmp_path, **over):
        (tmp_path / "manifest.yaml").write_text(textwrap.dedent(self.DOCKER_ONLY))
        return dict({"simulator": "hfim-sim-acme", "simulator_manifest": str(tmp_path)}, **over)

    def test_native_machine_runs_the_docker_form(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HFIM_RUNTIME", "native")
        r = sm.resolve_simulator(self._cfg(tmp_path), "1.1")
        assert r.form == "docker" and r.image == "hfim-sim-acme:0.1.0"
        data = sm.load_manifest(tmp_path / "manifest.yaml")
        assert sm.simulator_form("hfim-sim-acme", data, {}) == ("docker", sm.FORM_PRECEDENCE[4])

    def test_the_campaign_key_decides_after_the_machine_steps_aside(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HFIM_RUNTIME", "native")
        self._cfg(tmp_path)
        data = sm.load_manifest(tmp_path / "manifest.yaml")
        assert sm.simulator_form("hfim-sim-acme", data, {"runtime": "docker"}) == \
            ("docker", sm.FORM_PRECEDENCE[2])

    def test_a_campaign_that_asks_for_native_still_refuses(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HFIM_RUNTIME", "native")
        with pytest.raises(sm.SimulatorManifestError, match="no 'native' runtime form"):
            sm.resolve_simulator(self._cfg(tmp_path, runtime="native"), "1.1")

    def test_a_caller_that_asks_for_native_still_refuses(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HFIM_RUNTIME", raising=False)
        with pytest.raises(sm.SimulatorManifestError, match="no 'native' runtime form"):
            sm.resolve_simulator(self._cfg(tmp_path), "1.1", runtime="native")

    def test_a_package_with_no_form_still_refuses(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HFIM_RUNTIME", "native")
        (tmp_path / "manifest.yaml").write_text(textwrap.dedent("""
            name: hfim-sim-acme
            version: 0.1.0
            core: ">=1.1,<2"
            backends: [rtl]
            runtime: {}
        """))
        with pytest.raises(sm.SimulatorManifestError, match="no 'native' runtime form"):
            sm.resolve_simulator({"simulator": "hfim-sim-acme",
                                  "simulator_manifest": str(tmp_path)}, "1.1")

    def test_a_package_with_both_forms_keeps_native(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HFIM_RUNTIME", "native")
        monkeypatch.setenv("HFIM_SIM_QEMU", "/opt/q")
        (tmp_path / "manifest.yaml").write_text(QEMU_MANIFEST)
        assert _resolve_qemu(tmp_path).form == "native"


def test_an_older_installed_version_points_at_installing_the_pin(tmp_path, monkeypatch):
    """The command installs the pinned version from its tag;
    `hfim sim update` would take the newest release, which may be another."""
    d = tmp_path / "simulators" / "hfim-sim-qemu" / "9.2.2"
    d.mkdir(parents=True)
    (d / "manifest.yaml").write_text("name: hfim-sim-qemu\nversion: 9.2.2\n")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path))
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    with pytest.raises(sm.SimulatorManifestError,
                       match=r"Installed: hfim-sim-qemu@9\.2\.2\. Install it with "
                             r"`hfim sim install hfim-sim-qemu@9\.2\.3`\.$"):
        sm.resolve_simulator({"simulator": "hfim-sim-qemu@9.2.3"}, "1.11")
