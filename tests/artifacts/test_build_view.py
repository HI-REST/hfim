# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Build View.

build.sh is started from one BuildInvocation (arch, target, the Build
Settings, whether the SDK predates them). The Staleness service's loader
takes the included files and the Template Manifest from the resolution
instead of opening them a second time.
"""
from pathlib import Path

import pytest

from fim.core.artifacts.adapters.sdk import BuildInvocation
from fim.core.configuration import schema, sources


def test_the_view_holds_the_settings_and_their_options(sdk):
    sdk.write_sdk("1.2.0")
    sdk.write("campaigns/app/app.yaml", "benchmark: app\nbuild_runtime: newlib\n")
    sdk.campaign(build_optflag="-O3")
    svc = sdk.svc()
    view = svc.program.build_invocation(svc.loader.load(sdk.path()))
    assert isinstance(view, BuildInvocation)
    assert dict(view.settings) == {"build_optflag": "O3", "build_runtime": "newlib"}
    assert set(dict(view.settings)) <= set(schema.BUILD_SETTINGS)
    assert view.recorded_arguments[-4:] == ["--optflag", "O3", "--runtime", "newlib"]
    # hfim-sdk 1.2 runs with the boot layer named too.
    assert view.arguments[-6:] == ["--optflag", "O3", "--runtime", "newlib",
                                   "--startup", str(sdk.root / "startup" / "riscv64")]


def test_an_sdk_without_the_options_gets_none(sdk):
    """hfim-sdk 1.1 takes no Build Setting as an argument (it read a
    benchmark's fim.yaml, which 1.15 refuses); core passes it nothing."""
    sdk.write_sdk("1.1.0")
    svc = sdk.svc()
    view = svc.program.build_invocation(svc.loader.load(sdk.path()))
    assert view.legacy_sdk and view.arguments == ["--arch", "riscv64", "--target", "qemu-bare"]


def test_the_build_record_reads_each_source_once(sdk, monkeypatch):
    sdk.write_sdk("1.2.0")
    sdk.write("campaigns/app/app.yaml", "benchmark: app\nbuild_optflag: O2\n")
    reads = []
    real = sources.read_yaml
    real_hashed = sources.read_hashed

    def counting(path):
        reads.append(Path(path).name)
        return real(path)

    def counting_hashed(path):
        reads.append(Path(path).name)
        return real_hashed(path)

    # template_pins binds read_yaml when it is imported: before the patch,
    # whichever test runs first.
    from fim.core.configuration import resolver, template_pins  # noqa: F401
    monkeypatch.setattr(sources, "read_yaml", counting)
    monkeypatch.setattr(resolver, "read_yaml", counting)
    monkeypatch.setattr(sources, "read_hashed", counting_hashed)
    sdk.svc().record("build", sdk.request())
    per_resolution = {"c.yaml": 1, "app.yaml": 1, "hfim.yaml": 1}
    resolutions = reads.count("c.yaml")
    assert resolutions >= 1
    assert {n: reads.count(n) for n in per_resolution} == {n: resolutions for n in per_resolution}
