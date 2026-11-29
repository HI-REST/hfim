# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The OVP tests install tests/fixtures/ovp/manifest.yaml, a test copy of
the hfim-sim-ovp manifest. Against a checkout of the package
(HFIM_SIM_OVP_SRC, else a sibling of this repository) the copy must say
what the package says, so it cannot drift from the release it stands for."""
import yaml

from tests.ovp_support import MANIFEST, package_checkout


def test_fixture_manifest_matches_the_package():
    fixture = yaml.safe_load(MANIFEST.read_text())
    package = yaml.safe_load((package_checkout() / "manifest.yaml").read_text())
    for key in ("protocol", "version", "runtime", "host"):
        assert key in fixture, key
        assert fixture[key] == package.get(key), f"{key}: fixture {fixture[key]!r}, package {package.get(key)!r}"
    for key, value in fixture.items():
        assert package.get(key) == value, f"{key}: fixture {value!r}, package {package.get(key)!r}"
