# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A private, durable rollback checkpoint for changes made during a release switch."""

import base64
import copy
import json
import stat
import uuid
from pathlib import Path

from fim.provision import EXIT_ROLLED_BACK, Refused
from fim.provision.drain import marker
from fim.provision.lock import ServerLock, save_lock
from fim.provision.package import load_package
from fim.provision.plan import ACCOUNT_INPUT, account_env, account_secret
from fim.provision.release import from_lock
from fim.provision.switch import Switcher

JOURNAL = "/etc/hfim/provision/release-switch.json"
ENDPOINT_ENV = "/etc/hfim/endpoint.env"
UNIT_DIR = "/etc/systemd/system"


def _read_file(p, path):
    file = p.path(path)
    if file.is_symlink():
        raise Refused(f"unexpected symlink in managed service configuration: {path}")
    data = p.read(path)
    if data is None:
        if p.exists(path):
            raise Refused(f"cannot read managed service configuration {path}")
        return None
    st = file.stat()
    return {"bytes": base64.b64encode(data).decode(), "mode": stat.S_IMODE(st.st_mode),
            "uid": st.st_uid, "gid": st.st_gid}


def checkpoint(srv, lock, plan, release_id, sdk_replacement=None):
    """Capture service inputs, never result trees, before changing a running fleet."""
    p = srv.privilege
    names = set(lock.enabled_accounts()) | set(plan.accounts)
    paths = {ACCOUNT_INPUT, ENDPOINT_ENV}
    if plan.form == "docker":
        from fim.provision.forms.docker import RELEASE_PYTHON
        paths.add(RELEASE_PYTHON)
    else:
        # The candidate's account content writes its own copies of these.
        paths.update(f"{UNIT_DIR}/{unit.name}" for unit in srv.package.units("native"))
        paths.update(f"{UNIT_DIR}/fim-{name}.slice" for name in names)
    for name in names:
        paths.update((account_env(name), account_secret(name)))
        paths.update((lock.account(name) or {}).get("files", []))
        dropin = srv.form.access_dropin(name, plan.access)
        if dropin:
            paths.add(dropin[0])
    state = {"old": lock.data, "candidate": release_id, "accounts": sorted(names),
             "candidate_package": str(srv.package.checkout),
             "files": {k: _read_file(p, k) for k in sorted(paths)}}
    backup = None
    if sdk_replacement:
        backup = str(Path(sdk_replacement).parent.parent / (".sdk-rollback-" + uuid.uuid4().hex))
        state["sdk_move"] = [sdk_replacement, backup]
    p.write(JOURNAL, json.dumps(state).encode(), mode=0o600)
    return backup


def _restore_file(p, path, saved):
    if _read_file(p, path) == saved:
        return
    if saved is None:
        p.remove(path)
        return
    p.write(path, base64.b64decode(saved["bytes"]), mode=saved["mode"])
    current = p.path(path).stat()
    if (current.st_uid, current.st_gid) != (saved["uid"], saved["gid"]):
        result = p.run(["chown", f"{saved['uid']}:{saved['gid']}", str(p.path(path))])
        if result.returncode:
            raise Refused(f"cannot restore ownership of {path}: {result.stderr.strip()}")


def recover(srv, reason="the previous release switch was interrupted"):
    from fim.provision.plan import load_plan, server_plan_path

    p = srv.privilege
    raw = p.read(JOURNAL)
    if raw is None:
        return
    if srv.dry_run:
        raise Refused("an interrupted release switch requires recovery",
                      fix="run hfim server update without --dry-run")
    state = json.loads(raw)
    lock = ServerLock(state["old"])
    old = from_lock(lock.release(lock.active))
    active = lock.enabled_accounts()
    if not old:
        raise Refused("the release switch checkpoint lacks an active release")
    srv.out(f"Rollback: {state['candidate']} -> {old.release_id} ({reason})")
    # An installation without managed package metadata has the running
    # checkout as its only copy, so it stays the fallback.
    candidate = copy.copy(srv.form)
    candidate_path = state.get("candidate_package")
    if candidate_path and Path(candidate_path, "manifest.yaml").is_file():
        candidate.package = load_package(Path(candidate_path))
    form = copy.copy(srv.form)
    previous_package = (lock.data.get("package") or {}).get("path")
    if previous_package and Path(previous_package, "manifest.yaml").is_file():
        form.package = load_package(Path(previous_package))
    plan = load_plan(p.path(server_plan_path()))
    # Account membership and endpoint configuration come from the checkpoint's
    # lock and exact service files. Only SDK mounting changes the Compose files.
    legacy_plan = lock.data.pop("applied_plan", {}) or {}
    plan.sdk = lock.data.get("applied_sdk", legacy_plan.get("sdk", plan.sdk))
    if form.name == "docker" and not form.package.form("docker").get("sdk_compose"):
        plan.sdk = False
    form.use_plan(plan)
    lock.data["applied_sdk"] = plan.sdk

    errors = []
    try:
        if state.get("sdk_move"):
            dest, backup = state["sdk_move"]
            if p.exists(backup):
                if p.exists(dest):
                    p.move(dest, backup + ".failed")
                p.move(backup, dest)
        form.switch(old)
        for name in set(state["accounts"]) - set(active):
            if p.exists(account_env(name)) and state["files"][account_env(name)] is None:
                candidate.disable_account(name)
            elif candidate.name == "docker":
                candidate.remove_runtime_directory_rule(name)
        for path, saved in state["files"].items():
            _restore_file(p, path, saved)
        form.reload()
        for name in active:
            try:
                if form.name == "docker":
                    step = form.installed_runtime_directory_step(name)
                    if step is None:
                        candidate.remove_runtime_directory_rule(name)
                    elif not step.check():
                        step.change()
                form.restart_account(name)
            except (Refused, OSError) as exc:
                errors.append(f"{name}: {exc}")
        if lock.data.get("public_endpoint"):
            form.start_component("public_endpoint", ENDPOINT_ENV)
        elif state["files"][ENDPOINT_ENV] is None and form.component_running("public_endpoint"):
            form.stop_component("public_endpoint")
        failed = Switcher(form, srv.probe, srv.clock, lock, srv.out).health(active, old.release_id)
        if failed:
            errors.append(f"health check failed for {failed}")
    except (Refused, OSError) as exc:
        errors.append(str(exc))
    if errors:
        raise Refused(f"rollback to {old.release_id} is incomplete", items=errors,
                      fix="restore the failed service and repeat hfim server update")
    bad = lock.release(state["candidate"])
    if bad:
        bad["state"] = "broken"
    lock.data["healthy"] = old.release_id
    lock.finish()
    save_lock(p, lock)
    for name in state["accounts"]:
        p.remove(marker(name))
    p.remove(JOURNAL)
    raise Refused(f"{reason}; previous release {old.release_id} is active and healthy",
                  fix="correct the candidate and repeat the update", code=EXIT_ROLLED_BACK)
