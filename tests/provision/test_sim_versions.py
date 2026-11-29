# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The simulators of the plan on a Server.

(a) For each package of the plan's `simulators:`, `hfim server install` and
`update` install the package's newest release tag when the Machine Registry
lacks that version, beside the versions before it (a template may still
pin one); the dry run names the version.

(b) The prerequisite check covers the QEMU build tools and the compiler
each package builds benchmarks with (manifest sdk.toolchains); without it a
campaign fails at its first build. A missing one is a prerequisite, in native
form, unless the package's native install brings it
(`runtime.native.compilers: bundled`); doctor's server section reports it
for every installed version.
"""
import json

import pytest
import yaml

from fim.provision import EXIT_PREREQUISITES
from fim.provision.commands import HfimSimInstaller
from fim.provision.doctor import server_section
from fim.provision.plan import LOCK_PATH, MACHINE_HOME, NATIVE_ROOT
from fim.provision.privilege import FakePrivilege, Result

QEMU = "hfim-sim-qemu"
GCC = "riscv64-unknown-elf-gcc"


def _manifest(name=QEMU, version="9.2.4", bundled=False):
    native = {"install": "install.sh", "root": "${HFIM_SIM_QEMU}"}
    if bundled:
        native["compilers"] = "bundled"
    return {"name": name, "version": version, "core": ">=1.1,<2", "backends": ["qemu"],
            "sdk": {"build_target": "qemu-bare", "toolchains": {"riscv64": GCC}},
            "runtime": {"native": native}}


def _registry(box, name=QEMU):
    base = box.p(f"{MACHINE_HOME}/simulators/{name}")
    return sorted(d.name for d in base.iterdir()) if base.is_dir() else []


def _doctor(box, which):
    out = []
    ok = server_section(box.host.privilege, box.host.probe, box.host.form, cpu_count=8,
                        out=out.append, which=which)
    return ok, out


def _host_has(*programs):
    return lambda p: f"/usr/bin/{p}" if p in programs else None


# -- (a) the newest release, beside the versions before it ----------------------

def test_an_update_installs_the_newest_release_and_keeps_the_one_before(box):
    assert box.install("native") == 0, box.text
    assert _registry(box) == ["1.0.0"]
    box.sims.version = "1.1.0"                     # a release came out
    assert box.update() == 0, box.text
    assert _registry(box) == ["1.0.0", "1.1.0"]
    assert box.sims.versions[-1] == (QEMU, "1.1.0")
    lock = json.loads(box.p(LOCK_PATH).read_text())
    assert {"name": QEMU, "version": "1.1.0"} in lock["simulators"]


def test_the_dry_run_names_the_version_it_would_install(box):
    assert box.install("native") == 0
    box.sims.version = "1.1.0"
    assert box.install(dry_run=True) == 0
    assert (f"would install {QEMU}@1.1.0, its newest release, in native form into the "
            f"Machine Registry {MACHINE_HOME}") in box.lines, box.text
    assert _registry(box) == ["1.0.0"]             # nothing installed


def test_a_release_already_in_the_registry_is_not_installed_again(box):
    assert box.install("native") == 0
    assert box.install() == 0
    assert box.lines == ["nothing to do"]
    assert box.sims.installed == [QEMU]


def test_an_unreachable_repository_keeps_the_installed_versions(box):
    assert box.install("native") == 0
    box.sims.reachable = False
    assert box.install() == 0, box.text
    assert any(line.startswith(f"{QEMU}: its newest release is not known") for line in box.lines)
    assert box.sims.installed == [QEMU] and _registry(box) == ["1.0.0"]


def test_without_a_release_to_name_the_step_is_the_package_by_name(box):
    """The docker form's installer checks the Server Image, which holds the
    packages, and names no release: the step stays the name, as before."""
    class Image:
        installed = []

        def install(self, name):
            self.installed.append(name)
            return {"name": name, "in": "image"}
    box.srv.sims = Image()
    assert box.install("native") == 0, box.text
    assert Image.installed == [QEMU]
    assert box.install() == 0 and box.lines == ["nothing to do"]


# -- (b) the compiler each package declares ------------------------------------

def test_a_compiler_the_host_lacks_is_a_prerequisite_and_nothing_changes(box):
    box.sims.releases[QEMU] = _manifest()
    box.srv.which = _host_has()
    assert box.install("native") == EXIT_PREREQUISITES
    assert "prerequisites missing, nothing was changed" in box.text
    line = next(line for line in box.lines if GCC in line)
    assert f"{GCC} ({QEMU}@9.2.4)" in line and "gcc-riscv64-unknown-elf" in line, line
    assert not box.p(LOCK_PATH).exists() and box.sims.installed == []

    box.srv.which = _host_has(GCC)
    assert box.install("native") == 0, box.text


def test_a_package_that_bundles_its_compiler_needs_none_on_the_host(box):
    box.sims.releases[QEMU] = _manifest(bundled=True)
    box.srv.which = _host_has()
    assert box.install("native") == 0, box.text
    ok, out = _doctor(box, _host_has())
    assert ok, "\n".join(out)


def test_doctor_names_a_compiler_an_installed_version_lacks(box):
    box.sims.releases[QEMU] = _manifest()
    box.srv.which = _host_has(GCC)
    assert box.install("native") == 0, box.text
    assert _doctor(box, _host_has(GCC))[0]

    ok, out = _doctor(box, _host_has())            # the package was removed since
    assert not ok
    i = next(i for i, line in enumerate(out) if GCC in line)
    assert (f"{GCC}, the compiler {QEMU}@9.2.4 builds riscv64 benchmarks with, is neither in "
            f"its prefix's bin/ nor on PATH: a campaign on {QEMU}@9.2.4 cannot build") in out[i]
    assert "gcc-riscv64-unknown-elf" in out[i + 1] and out[i + 1].startswith("    fix: ")


def test_doctor_says_to_rebuild_a_package_whose_bundled_compiler_is_gone(box):
    box.sims.releases[QEMU] = _manifest(bundled=True)
    assert box.install("native") == 0, box.text
    box.p(f"{NATIVE_ROOT}/{QEMU}/9.2.4/bin/{GCC}").unlink()
    ok, out = _doctor(box, _host_has())
    assert not ok
    i = next(i for i, line in enumerate(out) if GCC in line)
    assert "its install puts it there" in out[i]
    assert out[i + 1].endswith(f"hfim sim update {QEMU}@9.2.4 --rebuild")


def test_the_docker_form_checks_no_compiler(box):
    """An image carries the compiler its package declares."""
    from fim.provision.commands import missing_compilers
    from fim.provision.plan import parse_plan
    box.sims.releases[QEMU] = _manifest()
    box.srv.which = _host_has()
    plan = parse_plan({"form": "docker", "accounts": {"ana": {"workers": 1}},
                       "simulators": [QEMU]})
    assert missing_compilers(box.srv, plan, {QEMU: box.sims.newest(QEMU)}) is None


# -- the installer of a real Server ---------------------------------------------

from tests.install.conftest import machine, packages  # noqa: E402,F401  (fixtures)


def test_the_native_installer_names_the_newest_release_tag(machine):
    """HfimSimInstaller asks the package's repository for its tags and reads
    the manifest of the highest one; hfim-sim-qemu has v9.2.2 and v9.2.3."""
    release = HfimSimInstaller(None, machine.work).newest(QEMU)
    assert release["version"] == "9.2.3"
    assert release["manifest"]["name"] == QEMU and release["manifest"]["version"] == "9.2.3"


class _Recording(FakePrivilege):
    def __init__(self, root):
        super().__init__(root, handler=lambda call: Result(0))


@pytest.mark.parametrize("beside,argv", [
    (None, [f"{QEMU}@9.2.3"]),                          # the release tag
    ("9.2.3", [QEMU, "CHECKOUT"]),                      # the checkout holds that version
    ("9.2.2", [f"{QEMU}@9.2.3"]),                       # an older checkout is not taken
])
def test_the_native_installer_builds_the_version_it_named(tmp_path, beside, argv):
    cwd = tmp_path / "admin"
    checkout = cwd / QEMU
    if beside:
        checkout.mkdir(parents=True)
        (checkout / "manifest.yaml").write_text(yaml.safe_dump(_manifest(version=beside)))
    else:
        cwd.mkdir()
    privilege = _Recording(tmp_path / "host")
    entry = HfimSimInstaller(privilege, cwd).install(QEMU, "9.2.3")
    assert entry == {"name": QEMU, "version": "9.2.3"}
    (call,) = privilege.calls
    i = call.argv.index("install")
    want = [str(checkout) if a == "CHECKOUT" else a for a in argv]
    assert call.argv[i + 1:] == [*want, "--no-update"]
    assert call.env["HFIM_RUNTIME"] == "native" and call.env["HFIM_HOME"] == MACHINE_HOME


def test_the_debian_package_of_a_declared_compiler():
    from fim.provision.hostdeps import compiler_dep, install_command
    debian = {"ID": "debian"}
    deps = [compiler_dep(GCC), compiler_dep("aarch64-linux-gnu-gcc")]
    assert install_command(deps, debian, euid=0) == \
        "apt install gcc-riscv64-unknown-elf gcc-aarch64-linux-gnu"
    assert install_command(deps, {"ID": "fedora"}, euid=0) is None   # no rule there
    assert compiler_dep("clang").package("debian") is None
