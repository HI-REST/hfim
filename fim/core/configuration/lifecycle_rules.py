# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The lifecycle surface's Cross-Setting Rules.

hooks, hook_timeout and coprocess are checked when the configuration is
resolved, and coprocess.injection is normalised into its alias
serial_feeder_cmd (one slot, two spellings) with coprocess.campaign kept as
the derived _coprocess_campaign. This Resolver step lives here, not in the
lifecycle consumer, so the consumer reads a View (HookSpec in
fim.core.hook_view) and no key. The placeholder scopes and the error type
stay with the lifecycle runtime, which needs them too.
"""

from typing import Any, Dict


def validate_and_normalize(config: Dict[str, Any], log=None) -> None:
    """Validate the whole lifecycle surface at setup; normalize the
    coprocess.injection form into serial_feeder_cmd (shared machinery).
    Mutates config in place. Raises LifecycleConfigError on any user error.
    """
    from fim.core.lifecycle import (COPROCESS_SCOPES, HOOK_POINTS, LifecycleConfigError,
                                    _check_cmd_scope, _coproc_entry, _positive_int, logger)
    log = log or logger

    hooks = config.get("hooks")
    if hooks is not None:
        if not isinstance(hooks, dict):
            raise LifecycleConfigError("hooks must be a mapping of point -> command")
        unknown = set(hooks) - set(HOOK_POINTS)
        if unknown:
            raise LifecycleConfigError(
                f"hooks: unknown point(s) {sorted(unknown)}; valid points: "
                f"{list(HOOK_POINTS)}. A silently ignored hook is the worst "
                f"outcome this surface can produce, so typos abort."
            )
        for point, cmd in hooks.items():
            if cmd is None or (isinstance(cmd, str) and not cmd.strip()):
                log.info("hooks.%s: empty command, explicit no-op", point)
                continue
            if not isinstance(cmd, str):
                raise LifecycleConfigError(f"hooks.{point} must be a string command")
            _check_cmd_scope(point, cmd)

    if "hook_timeout" in config:
        _positive_int(config["hook_timeout"], "hook_timeout")

    cop = config.get("coprocess")
    if cop is not None:
        if not isinstance(cop, dict):
            raise LifecycleConfigError("coprocess must be a mapping with campaign/injection")
        unknown = set(cop) - set(COPROCESS_SCOPES)
        if unknown:
            raise LifecycleConfigError(
                f"coprocess: unknown scope(s) {sorted(unknown)}; valid: "
                f"{list(COPROCESS_SCOPES)}")
        camp = _coproc_entry(cop.get("campaign"), "campaign")
        inj = _coproc_entry(cop.get("injection"), "injection")

        if camp:
            _check_cmd_scope("coprocess.campaign", camp["cmd"])
        if inj:
            _check_cmd_scope("coprocess.injection", inj["cmd"])

        # one slot, two spellings: the alias is not an additional slot
        if inj and config.get("serial_feeder_cmd"):
            raise LifecycleConfigError(
                "serial_feeder_cmd AND coprocess.injection are both set: they "
                "are the same slot (serial_feeder_cmd is an alias of coprocess.injection)")
        # two things feeding one PTY is always a bug
        if camp and (inj or config.get("serial_feeder_cmd")):
            raise LifecycleConfigError(
                "coprocess.campaign and coprocess.injection/serial_feeder_cmd "
                "are mutually exclusive: two things feeding one PTY")

        if inj:
            config["serial_feeder_cmd"] = inj["cmd"]
        config["_coprocess_campaign"] = camp
    elif config.get("serial_feeder_cmd"):
        log.info(
            "serial_feeder_cmd is the deprecated alias of coprocess.injection; "
            "behavior unchanged")
