# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
SerialFeederManager: prepares, launches, and stops the optional serial
feeder subprocess (a PTY-driven companion process for benchmarks that
need external UART input).

Extracted from BaseCampaign (third step of the SRP decomposition - see
faultlist_builder.py's module docstring for the overall rationale and
the naming constraint this follows too: kept as thin delegators on
BaseCampaign with the SAME method names, because tests call these
private methods directly).

Like InjectionPointSelector, this holds a live campaign reference rather
than copied values: self.qemu is a NEW object every injection (see
BaseCampaign._start_qemu_for_injection), so a stale reference captured
at construction time would call get_serial_pty_path() on last
injection's already-torn-down QEMU process instead of the current one.
self._feeder_cmd and self._serial_feeder are also genuinely owned by the
campaign's per-injection lifecycle (prepare -> launch -> stop, called
from different points across a single injection's execution), not
private state of this collaborator.
"""
import os
import shlex
import subprocess
from pathlib import Path
from typing import Optional

from fim.campaigns.base_campaign import CampaignExecutionError
from fim.core.hook_view import hook_spec


class SerialFeederManager:
    """Manages the optional serial_feeder_cmd subprocess for a campaign.

    Args:
        campaign: the owning BaseCampaign instance.
    """

    def __init__(self, campaign):
        self._campaign = campaign

    @property
    def _config(self):
        return self._campaign.config

    @property
    def _logger(self):
        return self._campaign.logger

    def prepare(self, injection_id: Optional[int] = None) -> None:
        """
        Start the serial feeder subprocess if configured.

        The feeder command is read from config['serial_feeder_cmd']. The
        following placeholders are substituted:
          - {pty}              actual PTY path allocated by QEMU
          - {benchmark_dir}    resolved benchmark source directory
          - {injection_outdir} per-injection results directory
                               (requires injection_id; dir is created if missing)

        Example config:
            serial_feeder_cmd: "python3 /path/to/feeder.py
                --pty {pty}
                --trajectory-log {injection_outdir}/trajectory.csv"
        """
        c = self._campaign
        hooks = hook_spec(self._config)
        feeder_cmd = hooks.feeder_cmd
        if not feeder_cmd:
            return

        pty_path = c.qemu.get_serial_pty_path()
        if not pty_path:
            self._logger.warning(
                "serial_feeder_cmd configured but QEMU did not allocate a PTY. "
                "Ensure serial_pty: true is set in config."
            )
            return

        # Substitute {pty} placeholder with actual PTY path
        cmd_str = feeder_cmd.replace('{pty}', pty_path)

        # Substitute {injection_outdir} - per-injection results dir. Created
        # eagerly so the feeder can write into it before output.txt lands.
        if '{injection_outdir}' in cmd_str:
            if injection_id is None or c.injection_file_writer is None:
                raise CampaignExecutionError(
                    "{injection_outdir} placeholder requires injection_id and "
                    "per-injection output to be enabled (save_per_injection)."
                )
            injection_dir = c.injection_file_writer._get_injection_dir(injection_id)
            injection_dir.mkdir(parents=True, exist_ok=True)
            cmd_str = cmd_str.replace('{injection_outdir}', str(injection_dir))

        # Resolve {benchmark_dir} placeholder
        if '{benchmark_dir}' in cmd_str:
            elf_path = hooks.elf_path or ''
            if elf_path:
                elf_p = Path(elf_path).resolve()
                if elf_p.parent.name == 'build':
                    bench_dir = str(elf_p.parent.parent)
                else:
                    bench_name = elf_p.stem
                    for suffix in ('_riscv64', '_aarch64'):
                        if bench_name.endswith(suffix):
                            bench_name = bench_name[:-len(suffix)]
                            break
                    for base in [Path('/opt/hfim/benchmarks'), Path('/srv/hfim')]:
                        candidate = base / bench_name
                        if candidate.exists():
                            bench_dir = str(candidate)
                            break
                    else:
                        bench_dir = str(elf_p.parent)
                cmd_str = cmd_str.replace('{benchmark_dir}', bench_dir)

        # Use user's venv or FIM venv for feeder
        from fim.core.machine_binding import feeder_venv
        user_venv = feeder_venv()
        if not user_venv:
            fim_venv = Path(__file__).resolve().parent.parent.parent / '.venv'
            if fim_venv.exists():
                user_venv = str(fim_venv)
        if user_venv and 'python3' in cmd_str and '/python3' not in cmd_str:
            cmd_str = cmd_str.replace('python3', os.path.join(user_venv, 'bin', 'python3'), 1)

        c._feeder_cmd = cmd_str

    def launch(self) -> None:
        """Launch the serial feeder subprocess (call right before execution)."""
        c = self._campaign
        if not c._feeder_cmd or c._serial_feeder is not None:
            return
        self._logger.info(f"Starting serial feeder: {c._feeder_cmd}")
        try:
            _feeder_env = dict(os.environ)
            if getattr(c, '_ckpt', None):
                # the guest will be loadvm-restored past the handshake:
                # expose the FACT; the feeder decides what it means.
                _feeder_env['FIM_CHECKPOINT_RESTORED'] = '1'
            c._serial_feeder = subprocess.Popen(
                shlex.split(c._feeder_cmd),
                env=_feeder_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except Exception as e:
            raise CampaignExecutionError(f"Failed to start serial feeder: {e}")

    def stop(self) -> None:
        """Stop the serial feeder subprocess if running."""
        c = self._campaign
        if c._serial_feeder is None:
            return

        try:
            c._serial_feeder.terminate()
            try:
                c._serial_feeder.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                c._serial_feeder.kill()
                c._serial_feeder.wait()
        except Exception as e:
            self._logger.debug(f"Serial feeder cleanup: {e}")
        finally:
            c._serial_feeder = None
