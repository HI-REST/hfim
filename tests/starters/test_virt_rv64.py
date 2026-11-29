# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline contract of the standalone QEMU virt export. No simulator is launched."""

import csv
import os
import select
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from fim.core.configuration.resolver import resolve
from fim.core.configuration.template_pins import template_pins
from fim.core.simulator_manifest import sdk_range

STARTER = Path(__file__).resolve().parents[2] / "starters/virt-rv64-qemu"


@pytest.fixture
def project(tmp_path):
    return shutil.copytree(STARTER, tmp_path / "motor-lab")


def config(project, name):
    return resolve(str(project / "campaigns" / f"{name}.yaml"))


def test_both_campaigns_follow_the_generic_board(project):
    pins = template_pins(project)
    assert pins.template == "hfim-template-virt-rv64-qemu"
    assert sdk_range(pins.sdk) == "==1.4.0"
    for name in ("fibonacci", "motor_controller"):
        settings = config(project, name)
        assert settings["benchmark"] == name
        assert settings["simulator"] == "hfim-sim-qemu@9.2.4"
        assert (settings["qemu_machine"], settings["qemu_cpu"], settings["num_cores"]) == (
            "virt", "rv64", 1)
        assert settings["fault_target"] == "register"
    fib = config(project, "fibonacci")
    assert not fib.get("serial_pty") and fib["injection_mode"] == "icount"
    motor = config(project, "motor_controller")
    assert motor["runtime"] == "native"
    assert Path(motor["elf_path"]) == project / "benchmarks/motor_controller/build/motor_controller_riscv64.elf"
    assert motor["serial_pty"] and motor["results"]["save_per_injection"]
    assert (motor["injection_mode"], motor["inject_at_symbol"]) == ("breakpoint", "fim_breakpoint")


@pytest.fixture
def terminal():
    pty = pytest.importorskip("pty")
    master, slave = pty.openpty()
    try:
        yield master, os.ttyname(slave)
    finally:
        os.close(master)
        os.close(slave)


def plant_command(project, path, outdir):
    # Use the resolved campaign's command, including paths containing spaces.
    command = config(project, "motor_controller")["serial_feeder_cmd"].format(
        benchmark_dir=project / "benchmarks/motor_controller", pty=path, injection_outdir=outdir)
    return shlex.split(command)


def test_production_controller_closes_the_loop_twice(project, tmp_path, terminal):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("host C compiler required for the UART peer")
    bench = project / "benchmarks/motor_controller"
    # Substitute only MMIO and the SDK's debugger/exit hooks in the host build.
    (tmp_path / "hfim.h").write_text("""
#include <stdint.h>
#define FIM_EXIT_FAILURE 1
void fim_init(void);
void fim_breakpoint(void);
_Noreturn void fim_exit(int);
""")
    host = tmp_path / "host.c"
    host.write_text("""
#include "hfim.h"
#include "uart.h"
#include <stdlib.h>
#include <unistd.h>
static unsigned hits;
void fim_init(void) {}
void fim_breakpoint(void) { ++hits; }
void fim_exit(int code) { _Exit(code ? code : (hits != 32)); }
void uart_enable_fifo(void) {}
uint8_t uart_read(void) {
    uint8_t b;
    if (read(0, &b, 1) != 1) _Exit(2);
    return b;
}
void uart_write(uint8_t b) { if (write(1, &b, 1) != 1) _Exit(2); }
""")
    peer = tmp_path / "controller"
    subprocess.run([cc, "-std=c11", "-Wall", "-Werror", "-I", tmp_path, "-I", bench / "src",
                    bench / "main.c", host, "-o", peer], check=True)
    master, path = terminal
    output = tmp_path / "injection 0"
    output.mkdir()
    command = plant_command(project, path, output)
    traces = []
    for _ in range(2):
        guest = subprocess.Popen([peer], stdin=master, stdout=master)
        try:
            subprocess.run(command, check=True, timeout=10)
            assert guest.wait(timeout=2) == 0
        finally:
            if guest.poll() is None:
                guest.kill()
                guest.wait()
        traces.append((output / "motor.csv").read_bytes())
    assert traces[0] == traces[1]
    with (output / "motor.csv").open() as trace:
        rows = [tuple(map(int, row)) for row in list(csv.reader(trace))[1:]]
    assert [r[0] for r in rows] == list(range(32))
    assert rows[0] == (0, 0, 30, 8)
    assert all(a[3] == b[1] for a, b in zip(rows, rows[1:]))
    assert rows[15][1] > 50 and rows[-1][1] < 40


def read_byte(master):
    assert select.select([master], [], [], 5)[0], "timed out waiting for plant"
    return os.read(master, 1)


@pytest.mark.parametrize("failure", ["timeout", "terminate", "wrong_tick"])
def test_plant_stops_a_failed_exchange(project, tmp_path, terminal, failure):
    master, path = terminal
    command = plant_command(project, path, tmp_path)
    if failure == "timeout":
        command += ["--timeout", "0.2"]
    plant = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    try:
        assert read_byte(master) == b"H"
        if failure == "terminate":
            plant.terminate()
        if failure == "wrong_tick":
            os.write(master, b"R")
            assert b"".join(read_byte(master) for _ in range(3)) == b"S\x00\x00"
            os.write(master, b"D\x01\x14")
        assert read_byte(master) == b"\xff"
        _, error = plant.communicate(timeout=2)
        assert plant.returncode != 0
        if failure != "terminate":
            assert ("timed out" if failure == "timeout" else "invalid drive frame") in error
        assert (tmp_path / "motor.csv").read_text().splitlines() == ["tick,speed,drive,next_speed"]
    finally:
        if plant.poll() is None:
            plant.kill()
            plant.wait()
