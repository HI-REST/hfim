# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A refusal for missing simulator build
dependencies, and the doctor line about them, print the exact package
command for the host's distribution. hfim installs no OS package itself."""
from pathlib import Path

import pytest

from fim.provision import hostdeps
from fim.provision.hostdeps import SIM_BUILD, describe, family, install_command, os_release

DEBIAN = {"ID": "debian", "VERSION_ID": "13"}
UBUNTU = {"ID": "ubuntu", "ID_LIKE": "debian"}
ROCKY = {"ID": "rocky", "ID_LIKE": "rhel centos fedora"}


def _deps(*names):
    by = {d.name: d for d in SIM_BUILD}
    return [by[n] for n in names]


def test_os_release_and_family(tmp_path):
    f = tmp_path / "os-release"
    f.write_text('PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_ID="13"\n')
    assert os_release(f)["ID"] == "debian"
    assert family(DEBIAN) == family(UBUNTU) == "debian"
    assert family(ROCKY) == "fedora"
    assert family({"ID": "opensuse-tumbleweed", "ID_LIKE": "opensuse suse"}) == "suse"
    assert family({"ID": "arch"}) == "arch" and family({"ID": "alpine"}) == "alpine"
    assert family({"ID": "plan9"}) is None and os_release(tmp_path / "none") == {}


def test_the_debian_command_for_meson_and_pixman():
    """A lab server with meson and pixman missing."""
    missing = _deps("meson", "pixman-1")
    assert install_command(missing, DEBIAN, euid=1000) == "sudo apt install meson libpixman-1-dev"
    assert install_command(missing, DEBIAN, euid=0) == "apt install meson libpixman-1-dev"
    assert install_command(missing, ROCKY, euid=1000) == "sudo dnf install meson pixman-devel"
    assert install_command([], DEBIAN) is None


def test_unknown_distribution_or_package_names_debian_as_example():
    missing = _deps("gdb-multiarch", "ninja")
    assert install_command(missing, ROCKY, euid=1000) is None    # no gdb-multiarch package
    line = describe(missing, None)
    assert "gdb-multiarch, ninja" in line and "sudo apt install gdb-multiarch ninja-build" in line
    assert describe(missing, "sudo apt install x") == \
        "gdb-multiarch, ninja (install them with: sudo apt install x)"


def test_libraries_are_checked_only_with_pkg_config():
    have = {"ninja", "meson", "gdb-multiarch", "cc"}
    seen = []

    def pc(module):
        seen.append(module)
        return module != "pixman-1"
    # No pkg-config: it is missing, and no library is claimed missing.
    got = hostdeps.missing_sim_build(which=lambda t: t if t in have else None, pc_exists=pc)
    assert [d.name for d in got] == ["pkg-config"] and seen == []
    have.add("pkg-config")
    got = hostdeps.missing_sim_build(which=lambda t: t if t in have else None, pc_exists=pc)
    assert [d.name for d in got] == ["pixman-1"]
    assert seen == ["glib-2.0", "pixman-1", "zlib"]


def test_refusal_names_the_install_command():
    from types import SimpleNamespace

    from fim.provision import Refused
    from fim.provision.steps import HostFacts, check_prerequisites
    facts = HostFacts(linux=True, systemd=True, python="/usr/bin/python3",
                      python_version="3.13", python_venv=True, git=True, docker=True,
                      sshd_dropins=True, sim_build=["meson", "pixman-1"],
                      sim_build_install="sudo apt install meson libpixman-1-dev")
    plan = SimpleNamespace(form="native", simulators=["hfim-sim-qemu"], redis_url=None,
                           ssh_tunnel=False, access=SimpleNamespace(accounts=True, port=None))
    with pytest.raises(Refused) as exc:
        check_prerequisites(facts, plan, None)
    items = " ".join(exc.value.items)
    assert "simulator build dependencies: meson, pixman-1 (install them with: sudo apt " \
           "install meson libpixman-1-dev)" in items
    assert "sudo apt install meson libpixman-1-dev" in exc.value.fix


def test_doctor_prints_the_install_command(tmp_path):
    """The doctor's server section: one failed line with the command as its
    fix, only for a native plan that builds a simulator."""
    from fim.provision.doctor import server_section
    from fim.provision.privilege import RootPrivilege
    root = tmp_path / "root"
    (root / "etc/hfim").mkdir(parents=True)
    (root / "etc/hfim/server.yaml").write_text(
        "version: 1\nform: native\nsimulators: [hfim-sim-qemu]\n"
        "accounts:\n  ana: {workers: 2}\n")
    lines = []
    ok = server_section(RootPrivilege(root), out=lines.append,
                        sim_build_deps=lambda: (["meson"], "sudo apt install meson"))
    assert not ok
    text = "\n".join(lines)
    assert "simulator build dependencies missing: meson" in text
    assert "fix: sudo apt install meson" in text
    lines = []
    server_section(RootPrivilege(root), out=lines.append, sim_build_deps=lambda: ([], None))
    assert "simulator build dependencies" not in "\n".join(lines)


def test_feeder_build_is_checked_on_its_own():
    """Python headers come from pkg-config, the compiler from PATH."""
    have = {"pkg-config"}
    got = hostdeps.missing_feeder_build(which=lambda t: t if t in have else None,
                                        pc_exists=lambda m: False)
    assert [d.name for d in got] == ["a C++ compiler (c++)", "Python headers"]
    have.add("c++")
    assert hostdeps.missing_feeder_build(which=lambda t: t if t in have else None,
                                         pc_exists=lambda m: m == "python3") == []


def test_the_feeder_build_install_line_per_family():
    deps = list(hostdeps.FEEDER_BUILD)
    assert install_command(deps, DEBIAN, euid=1000) == "sudo apt install python3-dev build-essential"
    assert install_command(deps, ROCKY, euid=0) == "dnf install python3-devel gcc-c++"


def _facts(**kw):
    from fim.provision.steps import HostFacts
    return HostFacts(linux=True, systemd=True, python="/usr/bin/python3",
                     python_version="3.13", python_venv=True, git=True, docker=True,
                     sshd_dropins=True, **kw)


def _plan(form):
    from types import SimpleNamespace
    return SimpleNamespace(form=form, simulators=[], redis_url=None, ssh_tunnel=False,
                           access=SimpleNamespace(accounts=True, port=None))


def test_a_native_server_without_python_headers_refuses_before_any_change():
    """Without Python headers the account content stops at pip, after the
    account's user is made, and the hint names an empty journal; the check
    refuses first. No simulator is needed for this one."""
    from fim.provision import Refused
    from fim.provision.steps import check_prerequisites
    with pytest.raises(Refused) as exc:
        check_prerequisites(_facts(feeder_build=["Python headers"],
                                   feeder_build_install="sudo apt install python3-dev"),
                            _plan("native"), None)
    assert "Feeder Venv build dependencies: Python headers (install them with: " \
           "sudo apt install python3-dev)" in " ".join(exc.value.items)


def test_the_docker_form_needs_no_python_headers():
    """Its accounts have no Feeder Venv: they run the Server Image's Python."""
    from fim.provision.steps import missing_prerequisites
    assert missing_prerequisites(_facts(feeder_build=["Python headers"]),
                                 _plan("docker"), None) == []


def test_doctor_names_the_feeder_build(tmp_path):
    from fim.provision.doctor import server_section
    from fim.provision.privilege import RootPrivilege
    root = tmp_path / "root"
    (root / "etc/hfim").mkdir(parents=True)
    (root / "etc/hfim/server.yaml").write_text(
        "version: 1\nform: native\naccounts:\n  ana: {workers: 2}\n")
    lines = []
    ok = server_section(RootPrivilege(root), out=lines.append,
                        feeder_build_deps=lambda: (["Python headers"],
                                                   "sudo apt install python3-dev"))
    assert not ok
    text = "\n".join(lines)
    assert "Feeder Venv build dependencies missing: Python headers" in text
    assert "fix: sudo apt install python3-dev" in text

