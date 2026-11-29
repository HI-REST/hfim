# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A release that names a prebuilt image is downloaded, not built.

The packages here carry runtime.docker.prebuilt in their manifests; the
fake docker of conftest answers `pull`, `tag` and the digest inspection.
Every outcome is checked from what a user sees (the printed lines, the
registry entry, doctor's origin line) and from what Docker was asked.
"""

from __future__ import annotations

import pytest
import yaml

from fim.core.simulator_manifest import (
    PREBUILT_FILE, SimulatorManifestError, prebuilt_image, resolve_simulator,
)

from .conftest import Org, run, sdk_files, sim_files

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
QEMU_REF = f"ghcr.io/hi-rest/hfim-sim-qemu@{A}"
XUANTIE_REF = f"ghcr.io/hi-rest/hfim-sim-qemu-xuantie@{A}"


def _with_prebuilt(name: str, version: str, prebuilt) -> dict:
    files = sim_files(name, version, "qemu", version)
    manifest = yaml.safe_load(files["manifest.yaml"])
    if prebuilt is not None:
        manifest["runtime"]["docker"]["prebuilt"] = prebuilt
    files["manifest.yaml"] = yaml.safe_dump(manifest, sort_keys=False)
    return files


@pytest.fixture(scope="module")
def prebuilt_org(tmp_path_factory) -> Org:
    org = Org(tmp_path_factory.mktemp("prebuilt-packages"))
    org.commit("hfim-sdk", sdk_files("1.3.0"), "hfim-sdk 1.3.0", tag="v1.3.0")
    org.commit("hfim-sim-qemu", _with_prebuilt("hfim-sim-qemu", "9.2.4", QEMU_REF),
               "qemu 9.2.4", tag="v9.2.4")
    org.commit("hfim-sim-qemu-xuantie",
               _with_prebuilt("hfim-sim-qemu-xuantie", "9.0.2",
                              {"ref": XUANTIE_REF, "platforms": ["linux/amd64"]}),
               "xuantie 9.0.2", tag="v9.0.2")
    org.commit("hfim-sim-gem5",
               _with_prebuilt("hfim-sim-gem5", "23.1.0", "ghcr.io/hi-rest/hfim-sim-gem5:23.1.0"),
               "gem5 23.1.0 with a tag, not a digest", tag="v23.1.0")
    return org


@pytest.fixture
def m(machine, prebuilt_org, monkeypatch):
    monkeypatch.setenv("HFIM_PACKAGE_ORG", prebuilt_org.url)
    machine.packages = prebuilt_org
    return machine


def _entry(m, name, version):
    return m.home / "simulators" / name / version


def _built(m) -> bool:
    return m.build_log.exists() and m.build_log.read_text().strip() != ""


# -- the manifest key --------------------------------------------------------

def test_the_key_is_a_reference_pinned_by_digest():
    plain = prebuilt_image({"runtime": {"docker": {"prebuilt": QEMU_REF}}})
    assert (plain.ref, plain.repository, plain.digest, plain.platforms) == (
        QEMU_REF, "ghcr.io/hi-rest/hfim-sim-qemu", A, ())
    assert plain.serves("linux/arm64")
    listed = prebuilt_image({"runtime": {"docker": {"prebuilt": {
        "ref": XUANTIE_REF, "platforms": ["linux/amd64"]}}}})
    assert listed.platforms == ("linux/amd64",)
    assert listed.serves("linux/amd64") and not listed.serves("linux/arm64")
    assert prebuilt_image({"runtime": {"docker": {"image": "x:1"}}}) is None
    assert prebuilt_image({"runtime": {"native": {}}}) is None


@pytest.mark.parametrize("bad", [
    "ghcr.io/hi-rest/hfim-sim-qemu:9.2.4",             # a tag can move
    "ghcr.io/hi-rest/hfim-sim-qemu@sha256:abc",         # not a whole digest
    f"hfim-sim-qemu@{A}",                               # no registry
    {"ref": QEMU_REF, "platforms": "linux/amd64"},      # not a list
    {"ref": QEMU_REF, "platforms": ["amd64"]},          # not os/arch
])
def test_a_reference_that_does_not_pin_one_image_is_refused(bad):
    with pytest.raises(SimulatorManifestError):
        prebuilt_image({"runtime": {"docker": {"prebuilt": bad}}})


# -- installing --------------------------------------------------------------

def test_a_release_with_a_prebuilt_image_is_pulled_tagged_and_registered(m, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qemu@9.2.4")
    assert rc == 0, out
    assert f"downloading prebuilt image {QEMU_REF} ... done" in out
    calls = m.docker_calls()
    assert f"docker pull --quiet {QEMU_REF}" in calls
    assert f"docker tag {QEMU_REF} hfim-sim-qemu:9.2.4" in calls
    assert not any(c.startswith("docker build") for c in calls)
    assert not _built(m), "build.sh ran although the image was pulled"
    entry = _entry(m, "hfim-sim-qemu", "9.2.4")
    # The same registry entry a build leaves, plus where the image came from.
    assert (entry / "manifest.yaml").read_bytes() == \
        m.packages.tracked("hfim-sim-qemu", "v9.2.4")["manifest.yaml"]
    assert (entry / ".hfim-commit").read_text().strip() == \
        m.packages.tag_commit("hfim-sim-qemu", "v9.2.4")
    assert (entry / PREBUILT_FILE).read_text().strip() == QEMU_REF
    assert "hfim-sim-qemu:9.2.4" in m.images.read_text().splitlines()

    from fim.install.simulators import origin
    assert origin(entry) == (f"release v9.2.4, commit "
                             f"{m.packages.tag_commit('hfim-sim-qemu', 'v9.2.4')[:7]}, "
                             f"prebuilt image {QEMU_REF}")
    # A campaign resolves the same local image name, and knows its source.
    sim = resolve_simulator({"simulator": "qemu@9.2.4"}, "1.15.0", runtime="docker")
    assert sim.image == "hfim-sim-qemu:9.2.4"
    assert sim.prebuilt == QEMU_REF


def test_a_digest_other_than_the_pinned_one_is_refused_not_built(m, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PULLED_DIGEST", B)
    rc, out, _ = run(capsys, "sim", "install", "qemu@9.2.4")
    assert rc == 1
    assert f"has {B}, not the {A}" in out
    assert "--from-source" in out
    assert not any(c.startswith("docker tag") for c in m.docker_calls())
    assert not _built(m)
    assert not (_entry(m, "hfim-sim-qemu", "9.2.4") / "manifest.yaml").exists()


def test_a_pull_that_fails_says_why_and_builds(m, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PULL_FAIL", "Error response from daemon: denied")
    rc, out, _ = run(capsys, "sim", "install", "qemu@9.2.4")
    assert rc == 0, out
    reasons = [l for l in out.splitlines() if l.startswith("not using the prebuilt image")]
    assert reasons == ["not using the prebuilt image: docker pull failed: Error response "
                       "from daemon: denied; building it instead"]
    assert _built(m)
    entry = _entry(m, "hfim-sim-qemu", "9.2.4")
    assert (entry / "manifest.yaml").is_file()
    assert not (entry / PREBUILT_FILE).exists()


def test_from_source_builds_without_asking_the_registry(m, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qemu@9.2.4", "--from-source")
    assert rc == 0, out
    assert not any(c.startswith("docker pull") for c in m.docker_calls())
    assert "downloading prebuilt image" not in out
    assert _built(m)
    assert not (_entry(m, "hfim-sim-qemu", "9.2.4") / PREBUILT_FILE).exists()


def test_rebuild_from_source_drops_the_prebuilt_note(m, capsys):
    assert run(capsys, "sim", "install", "qemu@9.2.4")[0] == 0
    entry = _entry(m, "hfim-sim-qemu", "9.2.4")
    assert (entry / PREBUILT_FILE).is_file()
    rc, out, _ = run(capsys, "sim", "update", "qemu@9.2.4", "--rebuild", "--from-source")
    assert rc == 0, out
    assert _built(m)
    assert not (entry / PREBUILT_FILE).exists()


def test_a_platform_the_image_is_not_for_builds_instead(m, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_DOCKER_PLATFORM", "linux/arm64")
    rc, out, _ = run(capsys, "sim", "install", "qemu-xuantie@9.0.2")
    assert rc == 0, out
    assert ("not using the prebuilt image: the prebuilt image is for linux/amd64 hosts, and "
            "this machine is linux/arm64; building it instead") in out
    assert not any(c.startswith("docker pull") for c in m.docker_calls())
    assert _built(m)


def test_a_listed_host_platform_pulls_by_digest_alone(m, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qemu-xuantie@9.0.2")
    assert rc == 0, out
    assert f"docker pull --quiet {XUANTIE_REF}" in m.docker_calls()
    assert not _built(m)


def test_a_manifest_key_without_a_digest_builds_and_says_why(m, capsys):
    rc, out, _ = run(capsys, "sim", "install", "gem5@23.1.0")
    assert rc == 0, out
    assert "not using the prebuilt image: runtime.docker.prebuilt" in out
    assert "not an image reference pinned by digest" in out
    assert not any(c.startswith("docker pull") for c in m.docker_calls())
    assert _built(m)


def test_a_checkout_is_always_built(m, capsys, tmp_path):
    src = m.clone("hfim-sim-qemu", tmp_path / "checkout", "v9.2.4")
    rc, out, _ = run(capsys, "sim", "install", "--path", str(src), "--no-update")
    assert rc == 0, out
    assert not any(c.startswith("docker pull") for c in m.docker_calls())
    assert _built(m)


def test_setup_downloads_the_pinned_simulator(m, capsys, monkeypatch):
    monkeypatch.chdir(m.repository(simulator="hfim-sim-qemu@9.2.4", sdk="hfim-sdk>=1.3,<2"))
    run(capsys, "setup")
    assert f"docker pull --quiet {QEMU_REF}" in m.docker_calls()
    assert (_entry(m, "hfim-sim-qemu", "9.2.4") / PREBUILT_FILE).is_file()
    assert not _built(m)


def test_setup_from_source_builds(m, capsys, monkeypatch):
    monkeypatch.chdir(m.repository(simulator="hfim-sim-qemu@9.2.4", sdk="hfim-sdk>=1.3,<2"))
    run(capsys, "setup", "--from-source")
    assert not any(c.startswith("docker pull") for c in m.docker_calls())
    assert _built(m)


def test_uninstall_removes_the_image_by_its_registry_reference_too(m, capsys):
    assert run(capsys, "sim", "install", "qemu@9.2.4")[0] == 0
    rc, out, _ = run(capsys, "uninstall")
    assert rc == 0, out
    assert f"  docker image {QEMU_REF}" in out
    assert "  docker image hfim-sim-qemu:9.2.4" in out
