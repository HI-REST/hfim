# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The docker Server Form: one Server Image built on the Server, one compose
project per account (`fim-<name>`) and one for Redis (`fim-redis`).

The Dockerfile, the compose file and the account script come from the
Server Package Manifest (`forms.docker`); compose services are named after
the Components. The image holds hfim, hfim-server and each simulator
package of the plan in native Simulator Form.

The account content is the same script as in the native form, run with
`--form docker`: it makes the Unix account (its uid is the uid of the
account's containers), the User Base, the Redis user and the env file that
compose reads with `--env-file`. That script runs the release's Python for
the Redis rules; in this form that Python is inside the Server Image, so
hfim hands it a small launcher (FIM_PYTHON).

The Active Release is the image tag in each env file (FIM_IMAGE). The old
image stays until every Health Check passes, and after:
pruning a release only marks the Server Lock.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
import shutil
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path
from typing import Dict, List, Optional

from fim.provision import Refused
from fim.provision.plan import (
    ADMIN_SECRET, MACHINE_HOME, MEMBER_GROUP, REDIS_DATA, account_env, account_login,
)
from fim.provision.release import VERIFY_IMPORTS, image_tag
from fim.provision.steps import Step

REDIS_CONTAINER = "fim-redis"
REDIS_PROJECT = "fim-redis"
REDIS_CONF = "/etc/hfim/redis/redis.conf"
RELEASE_PYTHON = "/etc/hfim/provision/release-python"
REDIS_WAIT_SECONDS = 30


def project(name: str) -> str:
    return f"fim-{name}"


def _env_value(text: Optional[bytes], key: str) -> Optional[str]:
    """The last value of `key` in an env file, or None."""
    value = None
    for line in (text or b"").decode(errors="replace").splitlines():
        if line.startswith(key + "="):
            value = line[len(key) + 1:]
    return value


def _copy_checkout(src: Path, dst: Path) -> None:
    """The files of a simulator checkout that git tracks, else the tree
    without its build directory: the image builds from a clean copy."""
    files = subprocess.run(["git", "-C", str(src), "ls-files", "-z"],
                           capture_output=True)
    names = [n for n in files.stdout.decode().split("\0") if n] \
        if files.returncode == 0 else []
    if not names:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git", "build"))
        return
    for name in names:
        target = dst / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if (src / name).is_file():
            shutil.copy2(src / name, target)


class DockerForm:
    name = "docker"

    def __init__(self, privilege, package, current: Optional[str] = None):
        self.privilege = privilege
        self.package = package
        self.current = current          # image tag of the Active Release
        self.simulators: List[str] = []
        self.pinned_simulators: Dict[str, str] = {}
        self.sdk_compose: Optional[Path] = None

    # -- what the commands tell the form ------------------------------------
    def use_plan(self, plan) -> None:
        self.simulators = list(plan.simulators)
        self.sdk_compose = None
        if plan.sdk:
            spec = self.package.form("docker")
            if not spec.get("sdk_compose"):
                raise Refused(f"{self.package.name}@{self.package.version} does not support "
                              "the Docker SDK registry",
                              fix="use a server package with forms.docker.sdk_compose, "
                                  "or set sdk: false for a server without an SDK")
            self.sdk_compose = self.package.file("docker", "sdk_compose")
            if not self.sdk_compose.is_file():
                raise Refused(f"the server package is missing {self.sdk_compose}",
                              fix="restore the complete server package checkout")

    def input_values(self) -> Dict[str, str]:
        """Lines of the account input file that only this form has."""
        return {"FIM_IMAGE": self.current} if self.current else {}

    def _compose(self, proj: str, *args: str, env_file: Optional[str] = None) -> List[str]:
        argv = ["docker", "compose", "-p", proj,
                "-f", str(self.package.file("docker", "compose"))]
        if self.sdk_compose:
            argv += ["-f", str(self.sdk_compose)]
        if env_file:
            argv += ["--env-file", env_file]
        return argv + list(args)

    def _run(self, argv, what: str, env=None):
        r = self.privilege.run(argv, env=env)
        if r.returncode != 0:
            raise Refused(f"{what} failed ({r.returncode}): "
                          f"{(r.stderr or r.stdout).strip()[-400:]}")
        return r

    def _image_env(self) -> Dict[str, str]:
        # A value in the environment wins over --env-file in compose, so the
        # Release Switch restarts on the new image before the env files are
        # written again.
        return {"FIM_IMAGE": self.current or ""}

    # -- releases -----------------------------------------------------------
    def _simulator_checkout(self, name: str) -> Path:
        """Found the way `hfim sim install` finds one, beside the hfim-server
        checkout first."""
        for guess in (self.package.checkout.parent / name, Path.cwd() / name,
                      Path.cwd().parent / name, Path.home() / name):
            if (guess / "manifest.yaml").is_file():
                return guess.resolve()
        raise Refused(f"the Server Image needs the simulator package {name}, and no "
                      f"checkout of it is beside {self.package.checkout}, here or in "
                      "the home directory",
                      fix=f"git clone the {name} repository next to "
                          f"{self.package.checkout}, then run this command again")

    def stage_release(self, selection, package, core_spec: str) -> Dict:
        if selection.image:
            ref = selection.image
            result = self.privilege.run(["docker", "image", "inspect", ref])
            if result.returncode:
                self._run(["docker", "pull", ref], f"pulling {ref}")
            result = self._run(["docker", "image", "inspect", ref], f"inspecting {ref}")
            details = json.loads(result.stdout)[0]
            image_metadata = details["Config"]
            labels = image_metadata.get("Labels") or {}
            if labels.get("org.hfim.server-release") != selection.release_id:
                raise Refused(f"image does not declare release {selection.release_id}")
            return {"image": ref, "image_id": details["Id"]}
        tag = image_tag(selection.release_id)
        work = Path(tempfile.mkdtemp(prefix="hfim-image-"))
        try:
            core_dir, sims_dir = work / "hfim-wheel", work / "simulators"
            core_dir.mkdir()
            sims_dir.mkdir()
            self._run([sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps",
                       "-w", str(core_dir), core_spec],
                      f"building the hfim wheel from {core_spec}")
            for name in self.simulators:
                _copy_checkout(self._simulator_checkout(name), sims_dir / name)
            argv = ["docker", "build", "-t", tag,
                    "--build-arg", f"FIM_RELEASE={selection.release_id}",
                    "--build-context", f"hfim-wheel={core_dir}",
                    "--build-context", f"simulators={sims_dir}",
                    "-f", str(package.file("docker", "image")), str(package.checkout)]
            r = self.privilege.run(argv)
            if r.returncode != 0:
                raise Refused(f"building the Server Image {tag} failed: "
                              f"{(r.stderr or r.stdout).strip()[-600:]}",
                              fix="the Active Release is unchanged; fix the cause and "
                                  "run this command again")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        ident = self.privilege.run(["docker", "image", "inspect", "-f", "{{.Id}}", tag])
        return {"image": tag, "image_id": ident.stdout.strip() or None}

    def verify_release(self, selection) -> bool:
        if selection.image:
            import_check = ("import fim,hfim_server,sys; from importlib.metadata import version; "
                            "assert fim.__version__ == sys.argv[1] and "
                            "version('hfim-server') == sys.argv[2]; "
                            "from pathlib import Path; "
                            "assert all(Path(p).is_file() for p in sys.argv[3:])")
            manifests = [f"/opt/hfim/home/simulators/{name}/{version}/manifest.yaml"
                         for name, version in self.pinned_simulators.items()]
            result = self.privilege.run(["docker", "run", "--rm", "--network", "none",
                                         selection.image, "python3", "-I", "-c", import_check,
                                         selection.core, selection.server, *manifests])
            return result.returncode == 0
        r = self.privilege.run(["docker", "run", "--rm", "--network", "none",
                                image_tag(selection.release_id),
                                "python3", "-P", "-c", VERIFY_IMPORTS])
        return r.returncode == 0 and r.stdout.strip().startswith(selection.core)

    def switch(self, selection) -> None:
        """The old image stays until every Health Check passes."""
        self.current = getattr(selection, "image", None) or image_tag(selection.release_id)

    def active_target(self) -> Optional[str]:
        return self.current

    # -- machine parts ------------------------------------------------------
    def _release_python(self, *mounts: str) -> List[str]:
        argv = ["docker", "run", "--rm", "-i", "--network", "none"]
        for m in mounts:
            argv += ["-v", f"{m}:{m}:ro"]
        return argv + [self.current or "", "python3", "-P"]

    def ensure_redis(self, plan, release_python: str) -> List[str]:
        """The managed Redis, as the compose project fim-redis, with the
        configuration rules of the release (`hfim_server.redis_acl`)."""
        if plan.redis_url:
            return []
        p = self.privilege
        conf = self._run(self._release_python() + ["-m", "hfim_server.redis_acl", "conf"],
                         "rendering the Redis configuration")
        p.write(REDIS_CONF, conf.stdout.encode(), mode=0o644)
        acl = f"{REDIS_DATA}/users.acl"
        lines = []
        if not p.exists(acl):
            seed = self._run(self._release_python(ADMIN_SECRET)
                             + ["-m", "hfim_server.redis_acl", "seed", ADMIN_SECRET],
                             "rendering the Redis admin user")
            p.write(acl, seed.stdout.encode(), mode=0o600)
            lines.append(f"seeded the Redis users file {acl}")
        self._run(self._compose(REDIS_PROJECT, "up", "-d", "redis"),
                  f"compose project {REDIS_PROJECT}")
        secret = (p.read(ADMIN_SECRET) or b"").decode().strip()
        for _ in range(REDIS_WAIT_SECONDS * 2):
            r = p.run(["docker", "exec", "-e", "REDISCLI_AUTH", REDIS_CONTAINER,
                       "redis-cli", "--no-auth-warning", "ping"],
                      env={"REDISCLI_AUTH": secret})
            if r.stdout.strip() == "PONG":
                return lines + [f"started {REDIS_CONTAINER} (data {REDIS_DATA})"]
            p.run(["sleep", "0.5"])
        raise Refused(f"{REDIS_CONTAINER} does not answer an authenticated PING",
                      fix=f"docker compose -p {REDIS_PROJECT} logs redis")

    def add_member(self, login: str) -> None:
        self.privilege.run(["usermod", "-aG", MEMBER_GROUP, login])

    # -- accounts -----------------------------------------------------------
    def _launcher(self) -> None:
        """FIM_PYTHON for the account script: the release's Python, which is
        inside the Server Image in this form."""
        text = ("#!/bin/sh\n"
                "# Written by hfim server install: the Python of the Active Server "
                "Release (docker form).\n"
                f"exec docker run --rm -i --network none -v /etc/hfim:/etc/hfim:ro "
                f"{self.current} python3 \"$@\"\n")
        self.privilege.write(RELEASE_PYTHON, text.encode(), mode=0o755)

    def _script_env(self) -> Dict[str, str]:
        return {"FIM_PYTHON": RELEASE_PYTHON}

    def apply_account(self, name: str, settings, input_file: str) -> None:
        self._launcher()
        argv = [str(self.package.file("docker", "account")), name,
                "--workers", str(settings.workers), "--form", "docker"]
        if settings.ssh_key:
            argv += ["--ssh-key", settings.ssh_key]
        argv += ["--machine-env", input_file]
        r = self.privilege.run(argv, env=self._script_env(), cwd=str(self.package.checkout))
        if r.returncode != 0:
            raise Refused(f"the account content for {name} failed ({r.returncode}): "
                          f"{(r.stderr or r.stdout).strip()[-400:]}")
        self._run(self._compose(project(name), "up", "-d", "gateway", "worker",
                                env_file=account_env(name)),
                  f"compose project {project(name)}", env=self._image_env())

    def _runtime_directory_step(self, name: str, mode: str, group: str) -> Step:
        helper = str(self.package.file("docker", "runtime_directory"))
        args = [name, mode, group]
        return Step(
            f"runtime-directory:{name}", f"repair the gateway socket directory for {name}",
            check=partial(self._runtime_directory_ready, [helper, "check", *args]),
            change=partial(self._run, [helper, "ensure", *args],
                           f"configuring the gateway socket directory for {name}"),
        )

    def runtime_directory_steps(self, plan) -> List[Step]:
        """Restore the boot rule or directory permissions without restarting a fleet."""
        if not self.package.form("docker").get("runtime_directory"):
            return []
        policy = plan.access.socket_values()
        return [self._runtime_directory_step(name, policy["FIM_RUNDIR_MODE"],
                                             policy["FIM_SOCKET_GROUP"])
                for name in plan.accounts]

    def installed_runtime_directory_step(self, name: str) -> Optional[Step]:
        """Use the account's existing access policy while preparing to drain it."""
        if not self.package.form("docker").get("runtime_directory"):
            return None
        env = self.privilege.read(account_env(name))
        mode = _env_value(env, "FIM_RUNDIR_MODE")
        if not mode or self.privilege.run(["id", "-u", account_login(name)]).returncode:
            return None
        return self._runtime_directory_step(name, mode, _env_value(env, "FIM_SOCKET_GROUP") or "")

    def _runtime_directory_ready(self, argv: List[str]) -> bool:
        return self.privilege.run(argv).returncode == 0

    def remove_runtime_directory_rule(self, name: str) -> None:
        if self.package.form("docker").get("runtime_directory"):
            self._run([str(self.package.file("docker", "runtime_directory")), "remove", name],
                      f"removing the gateway socket boot rule for {name}")

    def disable_account(self, name: str) -> None:
        """Containers stop, the Redis user goes, every file in the User Base stays."""
        self.privilege.run(self._compose(project(name), "down", env_file=account_env(name)),
                           env=self._image_env())
        self.remove_runtime_directory_rule(name)
        self._launcher()
        self.privilege.run([str(self.package.file("docker", "redis_user")),
                            name, "--delete"], env=self._script_env())

    def restart_account(self, name: str) -> None:
        self._run(self._compose(project(name), "up", "-d", "--force-recreate",
                                "gateway", "worker", env_file=account_env(name)),
                  f"restarting {project(name)}", env=self._image_env())

    def release_problems(self, name: str, release_id: str) -> List[str]:
        """A previous Redis worker heartbeat can outlive its container."""
        expected = self.privilege.run(["docker", "image", "inspect", "-f", "{{.Id}}", self.current])
        if expected.returncode or not expected.stdout.strip():
            return [f"cannot inspect the selected image {self.current}"]
        for service in ("gateway", "worker"):
            ids = self.privilege.run(self._compose(project(name), "ps", "-q", service,
                                                   env_file=account_env(name)))
            cids = ids.stdout.split()
            if ids.returncode or len(cids) != 1:
                return [f"{service} is not running"]
            result = self.privilege.run(["docker", "inspect", cids[0]])
            try:
                if result.returncode:
                    return [f"cannot inspect the {service} container"]
                container, = json.loads(result.stdout)
                if container["State"]["Status"] != "running" or container["State"].get("Paused"):
                    return [f"{service} is not running"]
                started = datetime.fromisoformat(container["State"]["StartedAt"].rstrip("Z")[:26] + "+00:00")
                if (datetime.now(timezone.utc) - started).total_seconds() < 3:
                    return [f"{service} has just started"]
                if container["Image"] != expected.stdout.strip():
                    return [f"{service} runs a different image from {self.current}"]
                service_metadata = container["Config"]
                if f"FIM_IMAGE={self.current}" not in service_metadata["Env"]:
                    return [f"{service} has an inconsistent FIM_IMAGE environment"]
            except (ValueError, TypeError, KeyError):
                return [f"invalid inspection result for {service}"]
        return []

    def worker_stopped(self, name: str) -> bool:
        """For explicit recovery, prove there is no running worker to interrupt."""
        result = self.privilege.run(["docker", "ps", "-q", "--filter",
                                     f"label=com.docker.compose.project={project(name)}",
                                     "--filter", "label=com.docker.compose.service=worker"])
        return result.returncode == 0 and not result.stdout.strip()

    def sdk_mount_problems(self, name: str) -> List[str]:
        """Check live containers, including those created before SDK delivery."""
        registry = f"{MACHINE_HOME}/sdk"
        problems = []
        for component in ("gateway", "worker"):
            ids = self.privilege.run(self._compose(project(name), "ps", "-q", component,
                                                   env_file=account_env(name)))
            if ids.returncode:
                problems.append(f"cannot inspect the account's {component} container")
                continue
            if not ids.stdout.strip():
                if not self.sdk_compose:
                    continue
                problems.append(f"{component} container is unavailable for an SDK mount check")
                continue
            for cid in ids.stdout.split():
                result = self.privilege.run(["docker", "inspect", "--format",
                                             "{{json .Mounts}}", cid])
                if result.returncode:
                    problems.append(f"cannot inspect the SDK mounts of {component}")
                    continue
                mounts = [m for m in json.loads(result.stdout) if m.get("Destination") == registry]
                if not self.sdk_compose:
                    if mounts:
                        problems.append(f"{component} still mounts {registry} with sdk: false")
                    continue
                source = self.privilege.path(registry).resolve()
                if not any(m.get("Type") == "bind" and m.get("RW") is False
                           and self.privilege.path(m["Source"]).resolve() == source
                           for m in mounts):
                    problems.append(f"{component} needs the read-only SDK registry at {registry}")
        return problems

    def account_problems(self, name: str) -> List[str]:
        """An account made again has a new uid, and its containers would run
        with the old one."""
        recorded = _env_value(self.privilege.read(account_env(name)), "FIM_ACCOUNT_UID")
        if recorded is None:
            return []
        r = self.privilege.run(["id", "-u", account_login(name)])
        actual = r.stdout.strip() if r.returncode == 0 else None
        if actual != recorded:
            return [f"{account_env(name)} runs the containers of {name} as uid {recorded}, "
                    f"and {account_login(name)} has "
                    + (f"uid {actual}" if actual else "no account")]
        return []

    # -- server Components (the Public Endpoint) ----------------------------
    def start_component(self, component: str, env_file: str) -> None:
        """A per-server Component of the manifest, as its own compose
        project `fim-<component>`, with the env file hfim wrote for it."""
        self._run(self._compose(project(component), "up", "-d", component,
                                env_file=env_file),
                  f"compose project {project(component)}", env=self._image_env())

    def stop_component(self, component: str) -> None:
        self.privilege.run(self._compose(project(component), "down"))

    def component_running(self, component: str) -> bool:
        r = self.privilege.run(["docker", "compose", "-p", project(component), "ps",
                                "--status", "running", "-q", component])
        return r.returncode == 0 and bool(r.stdout.strip())

    def access_dropin(self, name, access):
        return None

    def reload(self) -> None:
        return None

    def log_command(self, name: str, component: str) -> str:
        return f"docker compose -p {project(name)} logs --tail 20 {component}"

    def unit_state(self, name: str) -> Dict[str, str]:
        out = {}
        for component in ("gateway", "worker"):
            r = self.privilege.run(["docker", "compose", "-p", project(name), "ps",
                                    "--status", "running", "-q", component])
            out[component] = "active" if r.returncode == 0 and r.stdout.strip() else "inactive"
        return out


class DockerSimInstaller:
    """SimulatorInstaller of the docker form: the packages are built into the
    Server Image, so installing one is checking that the image has it
    registered in native form."""

    def __init__(self, form: DockerForm):
        self.form = form

    def install(self, name: str) -> Dict:
        r = self.form.privilege.run(
            ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh",
             self.form.current or "", "-c",
             f"ls /opt/hfim/home/simulators/{name}/*/manifest.yaml"])
        if r.returncode != 0 or not r.stdout.strip():
            raise Refused(f"the Server Image {self.form.current} has no {name} in its "
                          "Machine Registry",
                          fix="hfim server update (the image builds each simulator of "
                              "the plan)")
        return {"name": name, "in": self.form.current,
                "manifest": r.stdout.strip().splitlines()[0]}
