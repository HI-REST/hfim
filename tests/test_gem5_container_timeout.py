# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gem5 run in a container is named, and a timeout removes the container.

Killing the `docker run` client leaves its container running, so each hung
injection used to keep one gem5 busy for good. Offline: docker never runs.
"""

import subprocess

from fim.core import gem5_controller as gc


def test_a_timed_out_container_is_removed(tmp_path, monkeypatch):
    controller = gc.GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                   inject_config="/tmp/fim_inject.py", timeout_seconds=5)
    controller._mode = gc.MODE_DOCKER_IMAGE
    monkeypatch.setattr(controller, "_build_docker_image_cmd",
                        lambda *a, **k: ["docker", "run", "--rm", "img", "gem5.opt"])
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, 5)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(gc.subprocess, "run", run)
    result, timed_out, _ = controller._run_subprocess("/tmp/fim_inject.py", str(tmp_path), [], 5)
    assert timed_out and result is None
    started, removed = calls[0], calls[-1]
    name = started[started.index("--name") + 1]
    assert name.startswith("hfim-gem5-")
    assert removed == ["docker", "rm", "-f", name]


def test_a_native_run_is_not_renamed(tmp_path, monkeypatch):
    controller = gc.GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                   inject_config="/tmp/fim_inject.py", timeout_seconds=5)
    controller._mode = gc.MODE_NATIVE
    monkeypatch.setattr(controller, "_build_native_cmd", lambda *a, **k: ["gem5.opt", "x.py"])
    calls = []
    monkeypatch.setattr(gc.subprocess, "run",
                        lambda cmd, **k: calls.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0))
    controller._run_subprocess("/tmp/x.py", str(tmp_path), [], 5)
    assert calls == [["gem5.opt", "x.py"]]
