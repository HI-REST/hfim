# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Service aliases reuse the native package's templates and running accounts."""

from pathlib import Path

import pytest

from fim.provision import Refused
from fim.provision.layout_units import RECORD, UNIT_DIR, sync_unit_aliases
from fim.provision.lock import ServerLock, save_lock
from fim.provision.privilege import FakePrivilege, Result

FIRST = "fim-gateway@.service"
SECOND = "fim-worker@.service"
UNITS = [FIRST, SECOND]


@pytest.fixture
def host(tmp_path):
    priv = FakePrivilege(tmp_path)
    for name in UNITS + ["fim-unrelated.service"]:
        priv.write(f"{UNIT_DIR}/{name}", b"[Service]\nExecStart=/usr/bin/true\n")
    checkout = "/srv/package"
    manifest = Path(__file__).parent / "stub_server/manifest.yaml"
    priv.write(f"{checkout}/manifest.yaml", manifest.read_bytes())
    save_lock(priv, ServerLock({"form": "native", "package": {"path": checkout}}))
    return priv


def alias(host, name):
    return host.path(f"{UNIT_DIR}/h{name}")


def test_discovery_dry_run_apply_and_owned_rollback(host):
    # An operator already installed one correct alias and account override.
    alias(host, FIRST).symlink_to(FIRST)
    override = f"{UNIT_DIR}/fim-worker@ana.service.d/override.conf"
    host.write(override, b"[Unit]\nDescription=Ana worker\n")
    preview = []
    sync_unit_aliases(host, dry_run=True, out=preview.append)
    assert len(preview) == 1 and SECOND in preview[0]
    assert not host.exists(RECORD) and not host.calls

    sync_unit_aliases(host)
    sync_unit_aliases(host)
    for name in UNITS:
        assert alias(host, name).samefile(host.path(f"{UNIT_DIR}/{name}"))
    assert not alias(host, "fim-unrelated.service").exists()
    assert [c.argv for c in host.calls] == [["systemctl", "daemon-reload"]]

    host.remove("/srv/package/manifest.yaml")
    sync_unit_aliases(host, rollback=True)
    sync_unit_aliases(host, rollback=True)
    assert alias(host, FIRST).is_symlink()
    assert not alias(host, SECOND).is_symlink()
    assert host.exists(override) and not host.exists(RECORD)
    assert [c.argv for c in host.calls] == [["systemctl", "daemon-reload"]] * 2


@pytest.mark.parametrize("conflict", [
    "/usr/lib/systemd/system/hfim-worker@.service",
    "/run/systemd/system/hfim-worker@ana.service",
    "/usr/local/lib/systemd/system/hfim-worker@ana.service.d/override.conf",
    "/etc/systemd/system/hfim-worker@.service.requires/database.service",
    "/etc/systemd/system/hfim-.service.d/override.conf",
    "/etc/systemd/system/fim-worker@ana.service",
])
def test_collision_is_refused_before_installing_any_alias(host, conflict):
    host.write(conflict, b"operator configuration")
    with pytest.raises(Refused):
        sync_unit_aliases(host)
    assert host.read(conflict) == b"operator configuration"
    assert not alias(host, FIRST).is_symlink()
    assert not host.calls and not host.exists(RECORD)


def test_does_not_unmask_service(host):
    source = host.path(f"{UNIT_DIR}/{SECOND}")
    source.unlink()
    source.symlink_to("/dev/null")
    with pytest.raises(Refused, match="regular installed unit"):
        sync_unit_aliases(host)
    assert not alias(host, FIRST).is_symlink()


def test_retries_manager_reload_after_files_were_changed(host):
    host.handler = lambda call: Result(1, stderr="manager unavailable")
    with pytest.raises(Refused, match="daemon-reload"):
        sync_unit_aliases(host)
    assert alias(host, FIRST).is_symlink() and host.exists(RECORD)
    host.handler = None
    sync_unit_aliases(host)
    assert len(host.calls) == 2
    host.handler = lambda call: Result(1, stderr="manager unavailable")
    with pytest.raises(Refused, match="daemon-reload"):
        sync_unit_aliases(host, rollback=True)
    assert not alias(host, FIRST).is_symlink() and host.exists(RECORD)
    host.handler = None
    sync_unit_aliases(host, rollback=True)
    assert len(host.calls) == 4 and not host.exists(RECORD)


def test_rollback_refuses_replaced_alias_before_removing_any(host):
    sync_unit_aliases(host)
    alias(host, SECOND).unlink()
    alias(host, SECOND).symlink_to("/dev/null")
    with pytest.raises(Refused, match="modified alias"):
        sync_unit_aliases(host, rollback=True)
    assert alias(host, FIRST).is_symlink()
    assert alias(host, SECOND).readlink() == Path("/dev/null")
