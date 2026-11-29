# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A run that never reaches its trigger leaves a record of where it was."""
import logging

from fim.campaigns.base_campaign import BaseCampaign


class _Qemu:
    _stderr_lines = ["[icount] fim_init at instruction 0"]

    def _qmp_command(self, command, arguments=None):
        if command == "stop":
            return {"return": {}}
        return {"return": "CPU#0\n pc       0000000008001234\nCPU#1\n pc       0000000080000330\n"}

    def get_uart_output(self, wait_time=0.5):
        return "HSS boot\n*** Booting Zephyr OS ***\n"


class _Harness:
    def __init__(self, out):
        self.qemu = _Qemu()
        self.output_dir = str(out)
        self._diag_injection_id = 7
        self.logger = logging.getLogger("t")


def test_stall_is_recorded(tmp_path):
    summary = BaseCampaign._record_stall(_Harness(tmp_path), "hit 5 of 0x80000330", 90.0)
    assert summary == "fim_init reached; hart PCs 0x8001234 0x80000330"
    text = (tmp_path / "infra_diagnostics" / "injection_0007.txt").read_text()
    assert "Booting Zephyr" in text and "pc       0000000080000330" in text


def test_a_broken_qemu_does_not_raise(tmp_path):
    h = _Harness(tmp_path)
    h.qemu = None
    assert BaseCampaign._record_stall(h, "x", 1.0) == "fim_init not reached"
