# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The preflight asks a Server for the template's hfim-sdk."""
import pytest

from fim.remote.preflight import sdk_requirement

from .conftest import adapter_entry, fixed_service_kw


@pytest.mark.parametrize("template,want", [
    ({"sdk": "hfim-sdk@1.0"}, "hfim-sdk@1.0"),
    ({"sdk": "hfim-sdk@1.0", "build": "tools/build_all.sh"}, None),
    ({"sdk": "hfim-sdk@1.0", "build": "  "}, "hfim-sdk@1.0"),
    ({"build": "tools/build_all.sh"}, None),
    ({}, None),
])
def test_the_pin_is_sent_only_when_the_sdk_builds(template, want):
    assert sdk_requirement(template) == want


def _run(gw, member, base, monkeypatch, sdk_pin):
    from fim.remote.commands import run_remote
    from tests.artifacts.realrepo import RealRepo
    base.mkdir(parents=True)
    r = RealRepo(base, monkeypatch, kind="sdk")
    if sdk_pin:
        r.template["sdk"] = sdk_pin
        r.write_template()
    member.write_servers({"lab": adapter_entry("direct", gw, member)})
    gw.reset()
    out = []
    rc = run_remote("lab", str(r.path()), [], out=out.append,
                    service_kw=fixed_service_kw(r.root))
    pre = [q for q in gw.requests if q["path"] == "/v1/preflight"]
    puts = [q for q in gw.requests if q["method"] == "PUT"]
    return rc, out, pre[0]["body"] if pre else None, puts


def test_a_server_without_the_sdk_refuses_before_any_file_moves(gateway, member, tmp_path,
                                                                 monkeypatch):
    gateway.sdks = set()
    rc, out, pre, puts = _run(gateway, member, tmp_path / "a", monkeypatch, "hfim-sdk@1.0")
    assert rc == 1
    assert pre["requirements"]["sdk"] == "hfim-sdk@1.0"
    assert any("hfim-sdk@1.0" in line and "ask the Server administration" in line
               for line in out), out
    assert puts == []


def test_a_server_with_a_newer_sdk_accepts(gateway, member, tmp_path, monkeypatch):
    gateway.sdks = {"1.2.0"}
    rc, out, pre, puts = _run(gateway, member, tmp_path / "b", monkeypatch, "hfim-sdk@1.0")
    assert pre["requirements"]["sdk"] == "hfim-sdk@1.0"
    assert not any("requirement" in line and "sdk" in line for line in out), out
    assert rc == 0, out


def test_no_pin_sends_no_sdk_requirement(gateway, member, tmp_path, monkeypatch):
    gateway.sdks = set()
    rc, out, pre, puts = _run(gateway, member, tmp_path / "c", monkeypatch, None)
    assert "sdk" not in pre["requirements"]
    assert rc == 0, out
