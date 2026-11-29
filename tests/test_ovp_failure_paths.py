# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What the OVP backend says when this host cannot run it, and that it
leaves no driver process behind."""
import os
import signal
import time

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core.ovp_protocol import run_attempt
from fim.core.ovp_simulator import OVPSetupError
from tests.ovp_support import (
    LICENCE, all_text_under, golden_dir_from, install_package, new_controller, ovp_config,
)


def test_missing_runtime_and_licence(tmp_path, monkeypatch):
    """Each missing piece is named, with where HFIM looked."""
    install_package(tmp_path / "rt", monkeypatch, runtime=False)
    with pytest.raises(OVPSetupError, match="needs IMPERAS_HOME set on the execution host"):
        new_controller(ovp_config(tmp_path / "rt"))

    install_package(tmp_path / "lic", monkeypatch, licence=False)
    with pytest.raises(OVPSetupError, match="no OVP licence on this host: none of "
                                            "IMPERASD_LICENSE_FILE, LM_LICENSE_FILE"):
        new_controller(ovp_config(tmp_path / "lic"))

    paths = install_package(tmp_path / "model", monkeypatch)
    paths["model"].unlink()
    with pytest.raises(OVPSetupError, match="runtime file processor_model is missing: "
                                            "looked for .*model.so"):
        new_controller(ovp_config(tmp_path / "model"))

    install_package(tmp_path / "drv", monkeypatch, driver=False)
    with pytest.raises(OVPSetupError, match="hfim-ovp-driver .* does not exist"):
        new_controller(ovp_config(tmp_path / "drv"))

    install_package(tmp_path / "none", monkeypatch)
    monkeypatch.setenv("HFIM_SIM_OVP", str(tmp_path / "none" / "nowhere"))
    with pytest.raises(OVPSetupError, match="OVP simulator package: HFIM_SIM_OVP="):
        new_controller(ovp_config(tmp_path / "none"))


def test_no_licence_in_artifacts(tmp_path, monkeypatch):
    """The licence the host names reaches the driver's environment and
    no file HFIM writes."""
    install_package(tmp_path, monkeypatch, {"record_argv": str(tmp_path / "argv.jsonl")})
    c = new_controller(ovp_config(tmp_path))
    golden_dir_from(c, tmp_path)
    c.set_instruction_budget(3600)
    c.prepare_injection(FaultSpec(0, 500, "register", "a0", 3))
    c.inject_register_fault("a0", 8, instruction_count=500)
    run = c.continue_and_wait(timeout=30)
    assert run.completed
    assert c._env["IMPERASD_LICENSE_FILE"] == LICENCE
    assert "IMPERASD_LICENSE_FILE" in c.identity["licence"]
    for base in (tmp_path / "out", tmp_path / "golden"):
        for path, text in all_text_under(base):
            assert LICENCE not in text, path


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return False


def test_subprocess_cleanup_on_cancel_and_error(tmp_path, monkeypatch):
    """A driver that stops answering is killed at the host timeout, an
    exception in the host kills it too, and each attempt has its own dir."""
    paths = install_package(tmp_path, monkeypatch, {"outcome": "hang_host"})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    seen = []
    start = time.monotonic()
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 2.0,
                      fault={"id": 1, "reg": "a0", "coord": 5},
                      write_value=lambda original: original, on_spawn=seen.append)
    assert att.host_timeout and time.monotonic() - start < 20
    assert not _alive(seen[0].pid)

    seen.clear()

    def boom(original):
        raise RuntimeError("host side failed")
    with pytest.raises(RuntimeError, match="host side failed"):
        run_attempt(argv, dict(os.environ), str(tmp_path), 30.0,
                    fault={"id": 1, "reg": "a0", "coord": 5}, write_value=boom,
                    on_spawn=seen.append)
    seen[0].wait(timeout=10)
    assert not _alive(seen[0].pid)

    c = new_controller(ovp_config(tmp_path))
    a, b = c._attempt_dir("injection_0001"), c._attempt_dir("injection_0001")
    assert a != b and os.path.isdir(a) and os.path.isdir(b)


def test_elf_loading_outside_ram_is_refused_before_any_run(tmp_path, monkeypatch):
    """A witness linked with -Ttext has its headers in a LOAD segment at
    0x7ffff000, below the board's RAM, which the licensed loader refuses;
    the host refuses it at setup."""
    from tests.ovp_support import FIX
    install_package(tmp_path, monkeypatch, {"record_argv": str(tmp_path / "argv.jsonl")})
    with pytest.raises(OVPSetupError, match=r"loads 0x7ffff000-.*outside the board's RAM "
                                            r"0x80000000-0x87ffffff"):
        new_controller(ovp_config(tmp_path, elf=FIX / "below_ram.elf"))
    assert not (tmp_path / "argv.jsonl").exists()      # no driver was started


def test_a_driver_failure_says_what_the_driver_said(tmp_path, monkeypatch):
    """A golden whose driver exits before READY reports the runtime's own
    error lines, keeps them in driver.log, and never the licence value."""
    install_package(tmp_path, monkeypatch, {
        "platform_error": f"Error (LIC_NE) License path: {LICENCE}: not available"})
    c = new_controller(ovp_config(tmp_path))
    with pytest.raises(OVPSetupError) as e:
        c.run_golden(str(c._elf), timeout=30)
    msg = str(e.value)
    assert msg.startswith("the driver ended without a result (exit 1); the driver said: ")
    assert "Error (OP_FIP) Failed to build platform 'hfim'" in msg
    assert LICENCE not in msg and "<licence>" in msg
    log = next((tmp_path / "out").rglob("driver.log")).read_text()
    assert "Failed to build platform" in log and LICENCE not in log
