# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Campaign lifecycle surface: hooks and coprocesses.

Implements the benchmark-agnostic lifecycle surface:

- hooks: four blocking command points (campaign_start, injection_start,
  injection_end, campaign_end), run-to-exit, per-class failure policy.
- coprocess.campaign: a supervised companion process spanning the whole
  campaign, spoken to over the spawn's own pipes with a line protocol
  (CAMPAIGN_START / INJECTION_START -> READY / INJECTION_END /
  CAMPAIGN_END). One death policy for every way it can die.
- coprocess.injection: a supervised per-injection companion; exactly the
  serial_feeder_cmd semantics (which stays as its deprecated
  alias and shares the launch machinery in base_campaign).

Every user error aborts at setup (LifecycleConfigError); nothing fails
silently mid-campaign. Placeholders resolve with shlex quoting; the full
scope set is also exported as FIM_* environment variables.
"""

import os
import re
import select
import shlex
import subprocess
import time
from typing import Any, Dict, List, Optional

from fim.utils.logger import get_logger
from fim.core.configuration.lifecycle_rules import validate_and_normalize  # noqa: F401
from fim.core.hook_view import DEFAULT_HOOK_TIMEOUT, HookSpec, hook_spec

logger = get_logger("fim.core.lifecycle")


class LifecycleConfigError(Exception):
    """A lifecycle config error: always raised at setup, never mid-campaign."""


class LifecycleAbort(Exception):
    """The campaign coprocess is dead and cannot be recovered: the campaign
    must stop immediately (remaining injections recorded as not-run)."""


HOOK_POINTS = ("campaign_start", "injection_start", "injection_end", "campaign_end")
COPROCESS_SCOPES = ("campaign", "injection")

_CAMPAIGN_SCOPE = {
    "campaign_id", "campaign_outdir", "benchmark", "benchmark_dir",
    "elf", "seed", "num_injections", "golden_dir",
}
_INJECTION_SCOPE = _CAMPAIGN_SCOPE | {"injection_id", "injection_outdir", "pty"}

#: allowed placeholders per point (spec: out-of-scope IS unknown for that point)
POINT_SCOPES: Dict[str, set] = {
    "campaign_start": set(_CAMPAIGN_SCOPE),
    "injection_start": set(_INJECTION_SCOPE),
    "injection_end": _INJECTION_SCOPE | {"outcome"},
    "campaign_end": _CAMPAIGN_SCOPE | {"injections_csv"},
    # coprocess cmds resolve at spawn time with their scope's values
    "coprocess.campaign": set(_CAMPAIGN_SCOPE),
    "coprocess.injection": set(_INJECTION_SCOPE),
}

_TOKEN_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")

_DEF_HOOK_TIMEOUT = DEFAULT_HOOK_TIMEOUT
_DEF_READY_TIMEOUT = 120
_EVENT_WRITE_TIMEOUT = 10


def _tokens(cmd: str) -> List[str]:
    return _TOKEN_RE.findall(cmd)


def _check_cmd_scope(point: str, cmd: str) -> None:
    allowed = POINT_SCOPES[point]
    bad = [t for t in _tokens(cmd) if t not in allowed]
    if bad:
        raise LifecycleConfigError(
            f"{point} uses {{{bad[0]}}}, which does not exist at this "
            f"point's scope. Available here: "
            + " ".join("{%s}" % t for t in sorted(allowed))
        )


def resolve_cmd(cmd: str, values: Dict[str, Any]) -> str:
    """Interpolate placeholders with shlex quoting (a value can never smuggle
    shell syntax; paths with spaces work). Scope was validated at setup."""
    def sub(m):
        return shlex.quote(str(values[m.group(1)]))
    return _TOKEN_RE.sub(sub, cmd)


def scope_env(values: Dict[str, Any]) -> Dict[str, str]:
    """The extensible surface: every scope value as FIM_<NAME>."""
    return {f"FIM_{k.upper()}": str(v) for k, v in values.items()}


def _positive_int(val, what: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise LifecycleConfigError(f"{what} must be a positive integer, got {val!r}")
    return val


def _coproc_entry(raw, scope: str) -> Optional[Dict[str, Any]]:
    """Normalize a coprocess scope entry (string or dict) to {cmd, options}."""
    if raw is None:
        return None
    if isinstance(raw, str):
        if not raw.strip():
            return None  # empty string = explicit no-op (INFO at caller)
        return {"cmd": raw}
    if isinstance(raw, dict):
        allowed = {"cmd"} | ({"ready_timeout"} if scope == "campaign" else set())
        unknown = set(raw) - allowed
        if unknown:
            raise LifecycleConfigError(
                f"coprocess.{scope}: unknown option(s) {sorted(unknown)}; "
                f"valid: {sorted(allowed)}"
            )
        if "cmd" not in raw or not str(raw["cmd"]).strip():
            raise LifecycleConfigError(f"coprocess.{scope}: dict form requires cmd")
        out = {"cmd": str(raw["cmd"])}
        if "ready_timeout" in raw:
            out["ready_timeout"] = _positive_int(raw["ready_timeout"],
                                                 "coprocess.campaign.ready_timeout")
        return out
    raise LifecycleConfigError(
        f"coprocess.{scope} must be a command string or a dict, got {type(raw).__name__}")


def strip_for_fleet(config, log=None) -> bool:
    """Fleet-dispatched campaigns: lifecycle v1 is inline-sequential only.
    WARN loudly that the keys are ignored (never silent) and return whether
    there were any; the caller turns the lifecycle off in its RunContext.
    The configuration itself is read-only."""
    log = log or logger
    spec = config if isinstance(config, HookSpec) else hook_spec(config)
    present = list(spec.stated)
    if present:
        log.warning(
            "lifecycle keys %s are IGNORED under fleet dispatch: v1 of the "
            "lifecycle surface is inline-sequential only",
            present)
    return bool(present)


class CampaignCoprocess:
    """The persistent companion process and its line protocol."""

    def __init__(self, cmd: str, ready_timeout: int, log=None):
        self.cmd = cmd
        self.ready_timeout = ready_timeout
        self.logger = log or logger
        self.proc: Optional[subprocess.Popen] = None
        self._violations = 0

    def start(self, env: Dict[str, str], stderr_path: str) -> None:
        full_env = dict(os.environ)
        full_env.update(env)
        self._stderr_fh = open(stderr_path, "ab")
        self.proc = subprocess.Popen(
            shlex.split(self.cmd),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._stderr_fh, env=full_env,
        )
        self.logger.info("coprocess.campaign started: pid=%d", self.proc.pid)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _write_line(self, line: str) -> None:
        """Event write with a timeout: a full pipe (coprocess stopped
        reading) counts as death, never blocking-forever."""
        if not self.alive():
            raise LifecycleAbort("coprocess.campaign is dead (process exited)")
        fd = self.proc.stdin.fileno()
        data = (line + "\n").encode()
        deadline = time.monotonic() + _EVENT_WRITE_TIMEOUT
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LifecycleAbort(
                    "coprocess.campaign stopped reading stdin (write timeout): "
                    "declared dead")
            _, wl, _ = select.select([], [fd], [], remaining)
            if wl:
                try:
                    n = os.write(fd, data)
                except (BrokenPipeError, OSError):
                    raise LifecycleAbort("coprocess.campaign pipe broken: dead")
                data = data[n:]

    def _read_line(self, timeout: float) -> Optional[str]:
        fd = self.proc.stdout.fileno()
        buf = b""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            rl, _, _ = select.select([fd], [], [], remaining)
            if not rl:
                return None
            chunk = os.read(fd, 1)
            if not chunk:
                return None  # EOF = death, caller checks alive()
            if chunk == b"\n":
                return buf.decode(errors="replace")
            buf += chunk

    def send_event(self, line: str) -> None:
        self.logger.debug("coprocess <- %s", line)
        self._write_line(line)

    def await_ready(self) -> bool:
        """True when READY arrives; False on timeout. Protocol violations:
        first one fails this wait (caller decides), two consecutive kill."""
        while True:
            line = self._read_line(self.ready_timeout)
            if line is None:
                return False
            if line.strip() == "READY":
                self._violations = 0
                return True
            self._violations += 1
            self.logger.warning(
                "coprocess protocol violation (expected READY): %r", line)
            if self._violations >= 2:
                raise LifecycleAbort(
                    "coprocess.campaign: two consecutive protocol violations, "
                    "declared dead")
            return False

    def shutdown(self, grace: float = 5.0) -> None:
        if self.proc is None:
            return
        try:
            if self.alive():
                try:
                    self._write_line("CAMPAIGN_END")
                except LifecycleAbort:
                    pass
                deadline = time.monotonic() + grace
                while self.alive() and time.monotonic() < deadline:
                    time.sleep(0.1)
        finally:
            if self.alive():
                self.proc.kill()
            try:
                self._stderr_fh.close()
            except Exception:
                pass


class LifecycleManager:
    """Binds the surface to one campaign run. All methods are no-ops when
    the corresponding keys are absent (parity)."""

    def __init__(self, config, output_dir: str, log=None):
        # A HookSpec (fim.core.hook_view), or a configuration to take one from.
        self.spec = config if isinstance(config, HookSpec) else hook_spec(config)
        self.output_dir = str(output_dir)
        self.logger = log or logger
        self.hook_timeout = self.spec.hook_timeout
        # Respawn the campaign coprocess every N injections; set by the
        # campaign from its checkpoint policy (a Run Fact). 0 = never.
        self.recycle_every = 0
        self.coproc: Optional[CampaignCoprocess] = None
        self._campaign_values: Dict[str, Any] = {}
        self._retried_ids: set = set()

    # -- hooks ------------------------------------------------------------

    def _hook_cmd(self, point: str) -> Optional[str]:
        cmd = self.spec.hook(point)
        if cmd is None or not str(cmd).strip():
            return None
        return cmd

    def _run_hook(self, point: str, values: Dict[str, Any], log_dir: str) -> bool:
        """Run one hook to completion. Returns True on success."""
        cmd = self._hook_cmd(point)
        if cmd is None:
            return True
        resolved = resolve_cmd(cmd, values)
        env = dict(os.environ)
        env.update(scope_env(values))
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"hook_{point}.log")
        self.logger.info("hook %s: %s", point, resolved)
        try:
            with open(log_path, "ab") as fh:
                rc = subprocess.run(
                    resolved, shell=True, env=env,
                    stdout=fh, stderr=subprocess.STDOUT,
                    timeout=self.hook_timeout,
                ).returncode
        except subprocess.TimeoutExpired:
            self.logger.warning("hook %s timed out after %ds", point, self.hook_timeout)
            return False
        if rc != 0:
            self.logger.warning("hook %s exited %d (log: %s)", point, rc, log_path)
            return False
        return True

    # -- campaign scope ---------------------------------------------------

    def campaign_begin(self, values: Dict[str, Any]) -> None:
        """campaign_start hook (failure ABORTS) + coprocess spawn +
        CAMPAIGN_START event."""
        self._campaign_values = dict(values)
        if not self._run_hook("campaign_start", values, self.output_dir):
            raise LifecycleAbort(
                "hooks.campaign_start failed: environment is not sane, "
                "aborting before injection 1")
        camp = self.spec.coprocess_campaign
        if camp:
            self.coproc = CampaignCoprocess(
                resolve_cmd(camp["cmd"], values),
                camp.get("ready_timeout", _DEF_READY_TIMEOUT),
                self.logger,
            )
            self.coproc.start(scope_env(values),
                              os.path.join(self.output_dir, "coprocess.log"))
            self.coproc.send_event(f"CAMPAIGN_START {values['campaign_outdir']}")

    def injection_values(self, injection_id: int, pty: str = "") -> Dict[str, Any]:
        v = dict(self._campaign_values)
        v["injection_id"] = injection_id
        v["injection_outdir"] = os.path.join(
            self.output_dir, "injections", f"{injection_id:04d}")
        v["pty"] = pty
        return v

    def injection_begin(self, injection_id: int, pty: str) -> bool:
        """INJECTION_START -> READY for the campaign coprocess.

        Returns True to proceed. Returns False when THIS injection must be
        retried once (first READY timeout: the wrapper-heal window).
        Raises LifecycleAbort when the coprocess is dead for good.
        (The injection_start hook is the CALLER's job - once per injection -
        while this event fires per fresh guest, carrying its new PTY.)"""
        values = self.injection_values(injection_id, pty)
        if self.coproc is None:
            return True
        self.coproc.send_event(
            f"INJECTION_START {injection_id} {values['injection_outdir']} {pty}")
        if self.coproc.await_ready():
            return True
        if not self.coproc.alive():
            raise LifecycleAbort("coprocess.campaign died awaiting READY")
        if injection_id in self._retried_ids:
            raise LifecycleAbort(
                "coprocess.campaign: second READY timeout on injection "
                f"{injection_id}; declared dead. If this campaign aborts on "
                "injection 1 under a checkpoint, check the fim_init placement "
                "contract (anchor before external input was consumed).")
        self._retried_ids.add(injection_id)
        self.logger.warning(
            "READY timeout on injection %d: retrying once (guest reset + "
            "INJECTION_START re-sent; a wrapper-healed coprocess rejoins here)",
            injection_id)
        return False

    def _maybe_recycle_coprocess(self) -> None:
        """recycle_every valve: after N completed
        injections, kill and respawn the campaign coprocess (fresh feeder
        process; CAMPAIGN_START replayed). The escape hatch for harness
        drift; default 0 = never."""
        n = int(self.recycle_every or 0)
        if not n or self.coproc is None:
            return
        self._completed_count = getattr(self, '_completed_count', 0) + 1
        if self._completed_count % n != 0:
            return
        self.logger.info("coprocess recycle (every %d): respawning", n)
        try:
            self.coproc.shutdown(grace=2.0)
        except Exception:
            pass
        camp = self.spec.coprocess_campaign
        self.coproc = CampaignCoprocess(
            resolve_cmd(camp['cmd'], self._campaign_values),
            camp.get('ready_timeout', _DEF_READY_TIMEOUT), self.logger)
        self.coproc.start(scope_env(self._campaign_values),
                          os.path.join(self.output_dir, 'coprocess.log'))
        self.coproc.send_event(
            f"CAMPAIGN_START {self._campaign_values['campaign_outdir']}")

    def injection_completed(self, injection_id: int, outcome: str = "completed") -> None:
        """INJECTION_END event to the coprocess, right when execution ends
        (lets it reap per-injection children). outcome is the final one when
        classification is inline, the literal 'completed' otherwise (the
        HOOK always gets the final outcome; see run_injection_end_hook)."""
        if self.coproc is not None and self.coproc.alive():
            try:
                self.coproc.send_event(f"INJECTION_END {injection_id} {outcome}")
            except LifecycleAbort:
                # death here affects the NEXT injection_begin, not this result
                self.logger.warning("coprocess died on INJECTION_END delivery")
        self._maybe_recycle_coprocess()

    def run_injection_end_hook(self, injection_id: int, outcome: str) -> bool:
        """injection_end hook with the FINAL outcome (post-classification).
        Returns False when the hook failed (caller marks the injection)."""
        values = self.injection_values(injection_id)
        values["outcome"] = outcome
        return self._run_hook("injection_end", values, values["injection_outdir"])

    def injection_finish(self, injection_id: int, outcome: str) -> bool:
        """Event + hook in one step (paths where classification is inline)."""
        self.injection_completed(injection_id, outcome)
        return self.run_injection_end_hook(injection_id, outcome)

    def campaign_finish(self, injections_csv: str) -> None:
        if self.coproc is not None:
            self.coproc.shutdown()
        values = dict(self._campaign_values)
        values["injections_csv"] = injections_csv
        if not self._run_hook("campaign_end", values, self.output_dir):
            raise LifecycleAbort("hooks.campaign_end failed: campaign reported as failed")

    def abort_cleanup(self) -> None:
        """Guaranteed kill on campaign abort: no orphans."""
        if self.coproc is not None:
            try:
                self.coproc.shutdown(grace=1.0)
            except Exception:
                pass
