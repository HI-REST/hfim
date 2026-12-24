# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The golden run View.

What the QEMU golden run takes from the campaign configuration beyond the
launch itself (QemuLaunch) and the binaries (the Simulator Machine
Binding): the packaged simulator, the checkpoint locations, the register dump switch, and
how the run knows it is done and what it captures (observable outputs,
completion patterns, the state capture function). The gem5 and hardware
goldens act on their own Views (Gem5View, HardwareView). run_golden reads
these fields and no key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Tuple

DEFAULT_COMPLETION = ("VERIFICATION PASSED", "MISMATCH")


def default_completion_patterns(detection_string: Optional[str]) -> List[str]:
    """The UART lines that end a run publishing observables and stating no
    completion_patterns: the benchmark's detection string and its pass line,
    else the pass and mismatch lines. The campaign uses the same rule."""
    if detection_string:
        return [detection_string, "VERIFICATION PASSED"]
    return list(DEFAULT_COMPLETION)


def compared_variables(observable_outputs: Optional[Mapping[str, Any]]) -> List[Any]:
    """The observable variables a run compares. compare: false marks a
    witness-only variable; the campaign leaves it out of its end-of-run
    capture, so the golden must too, or every injection reports it
    "missing" and reads as SDC."""
    return [v for v in ((observable_outputs or {}).get("variables") or [])
            if v.get("compare") is not False]


def declares_nested_array(config: Mapping[str, Any]) -> bool:
    """Whether an observable is declared with more than one array dimension
    (float[3][4])."""
    outputs = config.get("observable_outputs")
    if not isinstance(outputs, Mapping):
        return False
    return any(isinstance(v, Mapping) and str(v.get("type") or "").count("[") > 1
               for v in outputs.get("variables") or [])


def memory_regions(observable_outputs: Optional[Mapping[str, Any]]) -> List[Any]:
    return list((observable_outputs or {}).get("memory_regions") or [])


@dataclass(frozen=True)
class GoldenSpec:
    elf_path: Optional[str]
    firmware_path: Optional[str]
    simulator: Optional[str]
    # The template's pin, when the campaign states another.
    template_simulator: Optional[str]
    checkpoint_locations: Tuple[Any, ...]
    checkpoint_stated: bool     # a checkpoint: block (checkpoint_policy parses it)
    save_register_dump: bool
    observable_outputs: Optional[Mapping[str, Any]]
    # observable_outputs is present in the configuration at all (the golden
    # keys its completion defaults on presence, the campaign on
    # a non-empty value; they differ only for an explicit empty value)
    observables_stated: bool
    completion_patterns: Optional[List[str]]
    detection_string: Optional[str]
    state_capture_function: Optional[str]
    # The files the campaign includes, as the Resolver read them.
    included_files: Tuple[Mapping[str, Any], ...]

    def golden_completion_patterns(self, fim_exit_known: bool) -> Optional[List[str]]:
        """Explicit patterns always end the run. The defaults apply only to a
        benchmark that publishes observables and has no fim_exit to stop at."""
        if self.completion_patterns:
            return list(self.completion_patterns)
        if self.observables_stated and not fim_exit_known:
            return default_completion_patterns(self.detection_string)
        return self.completion_patterns


def golden_spec(config: Optional[Mapping[str, Any]]) -> GoldenSpec:
    config = config or {}
    g = config.get
    results = g("results") or {}
    return GoldenSpec(
        elf_path=g("elf_path"),
        firmware_path=g("firmware_path"),
        simulator=g("simulator"),
        template_simulator=g("_template_simulator"),
        checkpoint_locations=tuple(g("checkpoint_locations") or ()),
        checkpoint_stated=g("checkpoint") is not None,
        save_register_dump=bool("results" in config and results.get("save_register_dump", False)),
        observable_outputs=g("observable_outputs"),
        observables_stated="observable_outputs" in config,
        completion_patterns=g("completion_patterns"),
        detection_string=g("detection_string"),
        state_capture_function=g("state_capture_function"),
        included_files=tuple(g("_included_files") or ()),
    )
