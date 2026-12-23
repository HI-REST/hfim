# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The `hfim` CLI is core's single entry point.

A laptop runs campaigns through this CLI, which calls the same modules a
script would.
"""

from __future__ import annotations

import textwrap

import pytest

from fim import __version__
from fim.cli import main

MANIFEST = textwrap.dedent("""
    name: hfim-sim-qemu
    version: 9.2.2
    core: ">=1.1,<2"
    backends: [qemu]
    sdk: {build_target: qemu-bare}
    runtime:
      docker: {image: "hfim-sim-qemu:9.2.2", root: /opt/qemu, binary: {riscv64: /opt/qemu/bin/qemu-system-riscv64}}
      native: {install: install.sh, root: "${HFIM_SIM_QEMU}", binary: {riscv64: "${HFIM_SIM_QEMU}/bin/qemu-system-riscv64"}}
""")


@pytest.fixture
def registry(tmp_path, monkeypatch):
    d = tmp_path / "simulators" / "hfim-sim-qemu" / "9.2.2"
    d.mkdir(parents=True)
    (d / "manifest.yaml").write_text(MANIFEST)
    monkeypatch.setenv("HFIM_HOME", str(tmp_path))
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    # No Server Plan: on a Server (/etc/hfim/server.yaml) `hfim doctor`
    # also judges the host's Server, and a Drift there made the doctor
    # tests fail on every lab run (tests/install/test_server_plan_path.py).
    monkeypatch.setenv("HFIM_SERVER_PLAN", str(tmp_path / "no-server-plan.yaml"))
    return tmp_path


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_command_is_an_error():
    with pytest.raises(SystemExit) as e:
        main([])
    assert e.value.code != 0


def test_doctor_reports_registered_simulators(registry, capsys, monkeypatch):
    from tests.install.conftest import sdk_files

    sdk = registry / "sdk" / "1.5.0"
    for name, content in sdk_files("1.5.0").items():
        path = sdk / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    monkeypatch.setenv("HFIM_SDK", str(sdk))
    monkeypatch.setenv("HFIM_RUNTIME", "native")   # no docker daemon needed
    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert "hfim-sim-qemu@9.2.2" in out
    assert f"hfim {__version__}" in out
    assert rc == 0, out


DOCKER_ONLY = textwrap.dedent("""
    name: hfim-sim-rtl
    version: 0.1.0
    core: ">=1.1,<2"
    backends: [rtl]
    runtime:
      docker: {image: "hfim-sim-rtl:0.1.0", root: /opt/hfim-rtl, binary: {riscv32: /opt/hfim-rtl/bin/sim}}
""")


def test_doctor_on_a_native_machine_names_the_docker_form_a_package_runs(registry, capsys,
                                                                          monkeypatch):
    """HFIM_RUNTIME=native (every Server account) and a package with a docker
    form only: doctor says what a campaign does, docker, and Docker is no
    longer optional on that machine."""
    import fim.cli as cli
    d = registry / "simulators" / "hfim-sim-rtl" / "0.1.0"
    d.mkdir(parents=True)
    (d / "manifest.yaml").write_text(DOCKER_ONLY)
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    assert cli._docker_form_packages() == ["hfim-sim-rtl"]
    main(["doctor"])
    out = capsys.readouterr().out
    assert "hfim-sim-rtl@0.1.0  runs docker " in out
    assert "hfim-sim-qemu@9.2.2  runs native " in out
    assert "which this package has no form for" not in out


def test_doctor_on_a_native_machine_without_docker_packages_needs_no_docker(registry,
                                                                            monkeypatch):
    import fim.cli as cli
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    assert cli._docker_form_packages() == []


def test_doctor_says_what_to_do_when_nothing_is_installed(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    rc = main(["doctor"])
    out = capsys.readouterr().out
    # The command that installs one from its release tag into HFIM_HOME, not
    # a clone beside the campaign directory.
    assert "No simulator installed" in out and "hfim sim install hfim-sim-qemu" in out
    assert "git clone" not in out
    assert rc == 1          # a machine that cannot run anything is not healthy


def test_sim_list(registry, capsys):
    assert main(["sim", "list"]) == 0
    out = capsys.readouterr().out
    assert "hfim-sim-qemu@9.2.2" in out and "backends=qemu" in out


def test_sim_list_without_packages(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "empty"))
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    assert main(["sim", "list"]) == 1


def test_core_carries_no_server_packages():
    """The split is real: importing core must not pull the server in."""
    import fim, pkgutil
    names = {m.name for m in pkgutil.walk_packages(fim.__path__, "fim.")}
    for gone in ("fim.api", "fim.worker", "fim.notify", "fim.batch", "fim.server"):
        assert gone not in names, f"{gone} still ships in core"


def test_core_has_no_server_dependencies():
    """fastapi / uvicorn / redis belong to hfim-server. httpx is in
    core as the client of Server API v1, not as a server part."""
    import pathlib, re
    text = pathlib.Path(__file__).resolve().parents[1].joinpath("pyproject.toml").read_text()
    deps = re.search(r"dependencies = \[(.*?)\]", text, re.S).group(1)
    for server_only in ("fastapi", "uvicorn", "redis"):
        assert server_only not in deps, f"{server_only} is a server dependency"


# ---- restructure step 6: templates -------------------------------------

def test_init_refuses_an_existing_directory(tmp_path, capsys):
    (tmp_path / "taken").mkdir()
    assert main(["init", "nezha-c906", str(tmp_path / "taken")]) == 1
    assert "already exists" in capsys.readouterr().err


def test_init_reports_the_known_templates_when_the_clone_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HFIM_TEMPLATE_ORG", "git@example.invalid:nobody")
    assert main(["init", "nezha-c906", str(tmp_path / "new")]) == 1
    err = capsys.readouterr().err
    assert "nezha-c906" in err and "polarfire-zephyr" in err


def test_init_seeds_a_detached_repository(tmp_path, monkeypatch):
    """A template is copied, not depended on: the new directory has no
    history and no remote, so it belongs to whoever ran the command."""
    import os
    import subprocess
    # A pre-commit hook runs its tests with GIT_DIR set; that would point
    # these git calls at the outer repository.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_DIR", "GIT_INDEX", "GIT_WORK_TREE",
                                "GIT_OBJECT", "GIT_COMMON"))}
    upstream = tmp_path / "upstream"
    (upstream / "campaigns").mkdir(parents=True)
    (upstream / "hfim.yaml").write_text("template: t\nversion: 1.0.0\n")
    subprocess.run(["git", "init", "-q"], cwd=upstream, env=env, check=True)
    subprocess.run(["git", "add", "-A"], cwd=upstream, env=env, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "seed"], cwd=upstream, env=env, check=True)

    dest = tmp_path / "campaign-repo"
    assert main(["init", str(upstream), str(dest), "--no-install"]) == 0
    assert (dest / "hfim.yaml").is_file()
    log = subprocess.run(["git", "log", "--format=%s"], cwd=dest, env=env,
                         capture_output=True, text=True)
    # Not the template's history: at most the one commit init makes of the
    # copy (none where git has no identity to commit with).
    assert log.stdout.strip() in ("",) or log.stdout.strip().startswith("Start from ")
    assert len(log.stdout.strip().splitlines()) <= 1
    remotes = subprocess.run(["git", "remote"], cwd=dest, env=env,
                             capture_output=True, text=True)
    assert remotes.stdout.strip() == ""                      # and no upstream


# -- sim install brings an existing checkout up to its remote ---------------

def _git(cwd, *args):
    import subprocess
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "HOME": str(cwd), "PATH": __import__("os").environ["PATH"]})


@pytest.fixture
def stale_checkout(tmp_path, monkeypatch):
    """A checkout at 9.2.2 whose remote has moved on to 9.2.3."""
    remote, upstream, local = tmp_path / "remote.git", tmp_path / "up", tmp_path / "hfim-sim-qemu"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(upstream))
    (upstream / "manifest.yaml").write_text(MANIFEST)
    _git(upstream, "add", "manifest.yaml")
    _git(upstream, "commit", "-qm", "9.2.2")
    _git(upstream, "push", "-q", "origin", "HEAD:main")
    _git(tmp_path, "clone", "-q", str(remote), str(local))
    (upstream / "manifest.yaml").write_text(MANIFEST.replace("9.2.2", "9.2.3"))
    _git(upstream, "commit", "-qam", "9.2.3")
    _git(upstream, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    return local


def _registered(home):
    return sorted(p.name for p in (home / "simulators" / "hfim-sim-qemu").iterdir())


def test_sim_install_updates_a_stale_checkout(stale_checkout, capsys):
    assert main(["sim", "install", "hfim-sim-qemu", str(stale_checkout), "--no-build"]) == 0
    assert "updated" in capsys.readouterr().out
    assert _registered(stale_checkout.parent / "home") == ["9.2.3"]


def test_sim_install_no_update_takes_the_checkout_as_it_is(stale_checkout):
    assert main(["sim", "install", "hfim-sim-qemu", str(stale_checkout),
                 "--no-build", "--no-update"]) == 0
    assert _registered(stale_checkout.parent / "home") == ["9.2.2"]


def test_sim_install_leaves_local_changes_alone(stale_checkout, capsys):
    (stale_checkout / "manifest.yaml").write_text(MANIFEST + "# mine\n")
    assert main(["sim", "install", "hfim-sim-qemu", str(stale_checkout), "--no-build"]) == 1
    assert "local changes" in capsys.readouterr().out
    assert "# mine" in (stale_checkout / "manifest.yaml").read_text()


def test_sim_update_pulls_and_registers_the_new_version(stale_checkout, capsys):
    assert main(["sim", "update", "hfim-sim-qemu", str(stale_checkout), "--dry-run"]) == 0
    assert "would be updated" in capsys.readouterr().out
    assert not (stale_checkout.parent / "home").exists()
    # build.sh is absent from the fixture, so "building" is a no-op here.
    assert main(["sim", "update", "hfim-sim-qemu", str(stale_checkout)]) == 0
    assert _registered(stale_checkout.parent / "home") == ["9.2.3"]


def test_sim_update_with_nothing_new_does_not_rebuild(stale_checkout, capsys):
    assert main(["sim", "update", "hfim-sim-qemu", str(stale_checkout)]) == 0
    capsys.readouterr()
    assert main(["sim", "update", "hfim-sim-qemu", str(stale_checkout)]) == 0
    assert "nothing to update" in capsys.readouterr().out


def test_sim_update_needs_an_installed_checkout(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["sim", "update", "hfim-sim-qemu"]) == 1
    assert "hfim sim install" in capsys.readouterr().out


# -- a template that builds its own benchmarks ------------------------------

@pytest.fixture
def own_build(tmp_path, monkeypatch):
    """A campaign repository whose hfim.yaml names its own build command."""
    (tmp_path / "hfim.yaml").write_text("template: t\nbuild: tools/build.sh\n")
    (tmp_path / "tools").mkdir()
    script = tmp_path / "tools" / "build.sh"
    script.write_text(
        "#!/bin/sh\necho \"$@\" > \"$(dirname \"$0\")/../called\"\n"
        "n=$(basename \"$1\"); mkdir -p build/$n\n"
        "touch build/$n/app.elf build/$n/fw.elf build/$n/sd.img\n")
    script.chmod(0o755)
    (tmp_path / "benchmarks" / "app").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_build_uses_the_templates_command(own_build):
    assert main(["build", "benchmarks/app"]) == 0
    assert (own_build / "called").read_text().strip() == str(own_build / "benchmarks" / "app")


CAMPAIGN = ("benchmark: app\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
            "target_registers: [x10]\nfault_model: single_bit_flip\ntimeout: 10\n")


def test_run_builds_when_the_boot_image_is_missing(own_build, capsys):
    # A board whose Build includes a Boot Image is not built while the
    # image is missing, even with the ELF in place.
    from fim.cli import _cmd_build, _prepare_campaign
    import argparse
    camp = own_build / "c.yaml"
    camp.write_text(CAMPAIGN + "elf_path: build/app/app.elf\n"
                    "firmware_path: build/app/fw.elf\nsd_image_path: build/app/sd.img\n")
    assert _prepare_campaign(str(camp), build=True, golden=True, explain=True) == 0
    assert "app: build: build" in capsys.readouterr().out
    assert _cmd_build(argparse.Namespace(benchmark="benchmarks/app", rest=[])) == 0
    (own_build / "build" / "app" / "sd.img").unlink()      # the ELF is still there
    assert _prepare_campaign(str(camp), build=True, golden=True, explain=True) == 0
    assert "app: build: build" in capsys.readouterr().out



def test_a_package_its_build_registered_is_not_announced_twice(stale_checkout, capsys):
    home = stale_checkout.parent / "home"
    entry = home / "simulators" / "hfim-sim-qemu" / "9.2.3"
    entry.mkdir(parents=True)
    _git(stale_checkout, "pull", "-q")
    (entry / "manifest.yaml").write_text((stale_checkout / "manifest.yaml").read_text())
    assert main(["sim", "install", "hfim-sim-qemu", str(stale_checkout), "--no-build"]) == 0
    assert "registered" not in capsys.readouterr().out


# -- hfim template update ----------------------------------------------------

@pytest.fixture
def template_and_copy(tmp_path, monkeypatch):
    """A template, a repository hfim init made from it, and a later
    template commit; the repository then changes some files itself."""
    up = tmp_path / "upstream"
    (up / "campaigns").mkdir(parents=True)
    lines = "".join(f"line {i}\n" for i in range(20))
    (up / "hfim.yaml").write_text("template: t\n")
    (up / "README.md").write_text(lines)
    (up / "campaigns" / "a.yaml").write_text("seed: 1\nnum_injections: 10\n")
    (up / "campaigns" / "b.yaml").write_text("seed: 1\n")
    (up / "old.txt").write_text("going\n")
    (up / "tool.sh").write_text("#!/bin/sh\necho 1\n")
    (up / "tool.sh").chmod(0o755)
    _git(tmp_path, "init", "-q", str(up))
    _git(up, "add", "-A")
    _git(up, "commit", "-qm", "v1")
    dest = tmp_path / "mine"
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@t"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@t")):
        monkeypatch.setenv(k, v)
    assert main(["init", str(up), str(dest), "--no-install"]) == 0
    # the template moves on
    (up / "README.md").write_text(lines.replace("line 2\n", "line 2 fixed\n"))
    (up / "campaigns" / "a.yaml").write_text("seed: 1\nnum_injections: 20\n")
    (up / "campaigns" / "b.yaml").write_text("seed: 2\n")
    (up / "new.yaml").write_text("added: true\n")
    (up / "old.txt").unlink()
    (up / "tool.sh").write_text("#!/bin/sh\necho 2\n")
    _git(up, "add", "-A")
    _git(up, "commit", "-qm", "v2")
    # and so does the copy
    (dest / "README.md").write_text(lines.replace("line 17\n", "line 17 mine\n"))
    (dest / "campaigns" / "b.yaml").write_text("seed: 99\n")
    (dest / "results").mkdir()
    (dest / "results" / "r.csv").write_text("x\n")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-qm", "my campaigns")
    monkeypatch.chdir(dest)
    return up, dest


def test_init_records_where_the_copy_came_from(template_and_copy):
    import yaml
    _, dest = template_and_copy
    rec = yaml.safe_load((dest / ".hfim" / "template.yaml").read_text())
    assert rec["url"].endswith("upstream") and len(rec["commit"]) == 40


def test_template_update_dry_run_changes_nothing(template_and_copy, capsys):
    _, dest = template_and_copy
    before = (dest / "campaigns" / "a.yaml").read_text()
    main(["template", "update", "--dry-run"])
    assert "would be updated" in capsys.readouterr().out
    assert (dest / "campaigns" / "a.yaml").read_text() == before
    assert (dest / "old.txt").is_file()


def test_template_update_merges_and_reports_conflicts(template_and_copy, capsys):
    import os
    _, dest = template_and_copy
    assert main(["template", "update"]) == 1           # one conflict
    out = capsys.readouterr().out
    assert "num_injections: 20" in (dest / "campaigns" / "a.yaml").read_text()
    readme = (dest / "README.md").read_text()
    assert "line 2 fixed" in readme and "line 17 mine" in readme
    assert "<<<<<<< yours" in (dest / "campaigns" / "b.yaml").read_text()
    assert "campaigns/b.yaml" in out.split("CONFLICTS")[1]
    assert (dest / "new.yaml").is_file() and not (dest / "old.txt").exists()
    assert os.access(dest / "tool.sh", os.X_OK)
    assert (dest / "results" / "r.csv").read_text() == "x\n"
    # recorded: once the update is committed, a second run has nothing left
    _git(dest, "add", "-A")
    _git(dest, "commit", "-qm", "template update")
    assert main(["template", "update"]) == 0
    assert "up to date" in capsys.readouterr().out


def test_template_update_without_a_record_asks_for_the_base(template_and_copy, capsys):
    _, dest = template_and_copy
    (dest / ".hfim" / "template.yaml").unlink()
    assert main(["template", "update"]) == 1
    assert "--base" in capsys.readouterr().out


def test_init_makes_a_first_commit(template_and_copy):
    import subprocess
    _, dest = template_and_copy
    log = subprocess.run(["git", "-C", str(dest), "log", "--format=%s"],
                         capture_output=True, text=True).stdout.splitlines()
    assert log[-1].startswith("Start from ") and len(log) == 2   # + "my campaigns"


def test_template_update_refuses_uncommitted_changes(template_and_copy, capsys):
    _, dest = template_and_copy
    (dest / "campaigns" / "mine.yaml").write_text("seed: 5\n")
    assert main(["template", "update"]) == 1
    assert "not committed" in capsys.readouterr().out
    assert main(["template", "update", "--allow-dirty"]) == 1     # still the b.yaml conflict
    assert "num_injections: 20" in (dest / "campaigns" / "a.yaml").read_text()
    assert (dest / "campaigns" / "mine.yaml").read_text() == "seed: 5\n"


def test_init_without_a_git_identity_says_how_to_commit(tmp_path, capsys, monkeypatch):
    import subprocess
    up = tmp_path / "up"
    up.mkdir()
    (up / "hfim.yaml").write_text("template: t\n")
    _git(tmp_path, "init", "-q", str(up))
    _git(up, "add", "-A")
    _git(up, "commit", "-qm", "v1")
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("EMAIL", "")
    dest = tmp_path / "mine"
    rc = main(["init", str(up), str(dest), "--no-install"])
    out = capsys.readouterr().out
    assert rc == 0 and (dest / "hfim.yaml").is_file()
    if "no first commit" in out:          # git refused without an identity
        assert "git add -A && git commit" in out


# -- doctor and resolve_simulator agree on the Simulator Form --

def test_doctor_simulator_form_matches_resolve_simulator(tmp_path, monkeypatch, capsys):
    from fim.core.simulator_manifest import FORM_PRECEDENCE, simulator_form
    data = {"runtime": {"docker": {"image": "x"}, "native": {"root": "/opt/x"}}}
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    # HFIM_RUNTIME wins over the campaign's runtime: key.
    assert simulator_form("hfim-sim-qemu", data, {"runtime": "docker"}) == \
        ("native", FORM_PRECEDENCE[1])
    monkeypatch.delenv("HFIM_RUNTIME")
    assert simulator_form("hfim-sim-qemu", data, {"runtime": "docker"}) == \
        ("docker", FORM_PRECEDENCE[2])
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    assert simulator_form("hfim-sim-qemu", data, {}) == ("native", FORM_PRECEDENCE[1])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    main(["doctor"])
    out = capsys.readouterr().out
    assert "runtime: native, from HFIM_RUNTIME (it comes before a campaign's runtime: key)" in out
    assert "forced by HFIM_RUNTIME" not in out


def test_init_names_the_flop_campaign_of_an_rtl_template(tmp_path):
    """The RTL templates name their flip-flop campaign flop.yaml (hfim 1.25.2,
    was register.yaml): `hfim init` still names it, not a cache campaign."""
    from fim.cli import _first_campaign
    d = tmp_path / "campaigns" / "mmult"
    d.mkdir(parents=True)
    (d / "mmult.yaml").write_text("benchmark: mmult\n")
    for name in ("cache_l1d", "cache_l1i", "flop", "gpr", "memory_bss"):
        (d / f"{name}.yaml").write_text("include: mmult.yaml\n")
    assert _first_campaign(tmp_path) == "campaigns/mmult/flop.yaml"
    (d / "flop.yaml").rename(d / "register.yaml")
    assert _first_campaign(tmp_path) == "campaigns/mmult/register.yaml"
