# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Rebuild native mmult inputs from the two 1.15.4 controls, never candidate keys."""
from __future__ import annotations

import json

from fim.core.artifacts.records import (
    InputFingerprint, InputRecord, canonical_json, setting_value, sha256_bytes,
)
from tests.tools.compare_qemu_baseline import FIXTURES, ParityMismatch

# The package descriptor changed. Both digests cover exactly these executables.
_RELEASE = "205fc40c2528a59133c4831935eebec453691093624f04158a508ed49fdc5f06"
_INSTALLED = "a896d13017e9ef46fde8ae9ecc22bfa913700da468adfdfe52edc3eca1558112"
_SIM = ("simulator", "hfim-sim-qemu@9.2.4")
_VERSION = ("measurement", "measurement_version")
_CHECKPOINT = ("checkpoint_key", "record_key")
_PARENTS = {"build": None, "golden": "build", "checkpoint": "golden", "campaign": "golden"}


def _native(manifest):
    return "native:" + sha256_bytes(canonical_json({
        "form": "native",
        "manifest": "sha256:" + manifest,
        "binaries": {
            "arm": "sha256:7b23a00776e22eac8e64d1013c81950ecfbbb457d129a2f99d9cc6d64d746233",
            "aarch64": "sha256:a8936eb711719960af395c7fc6405fcffe2290564156be39274948ec4c4fcf1f",
            "riscv64": "sha256:554f028ae30ae6ee969de342c5cfd50789c6bb8ceb1206ce4ffeb38f8607871f",
        },
        "plugins": {
            "icount_breakpoint": "sha256:44f290169d5e410ac144b3ff904b4b9b46c15cb73e054c899ab721cafa8ce572",
        },
    }))


def _chain(fields):
    records = {}
    for kind, parent in _PARENTS.items():
        values = fields[kind].copy()
        if kind == "campaign":
            values[_CHECKPOINT] = records["checkpoint"].key
        records[kind] = InputRecord(
            artifact_kind=kind,
            parent_key=records[parent].key if parent else None,
            fingerprints=tuple(InputFingerprint(*k, v) for k, v in values.items()),
        )
    return records


def control_inputs(width, *, measurement="3", descriptor=_RELEASE):
    """Expand the shared fixture and the one explicit legacy-width input."""
    if width not in (32, 64):
        raise ValueError(f"unknown width {width}")
    raw = json.loads((FIXTURES / "mmult-inputs.json").read_text(encoding="utf-8"))
    fields = {k: {(c, n): v for c, n, v in rows} for k, rows in raw.items()}
    if width == 32:
        fields["campaign"]["injection_plan", "bit_width"] = "32"
    # This fixed set of fields describes the released register campaign.
    if fields["golden"][_SIM] != _native(_RELEASE) or fields["checkpoint"][_SIM] != _native(_RELEASE):
        raise ParityMismatch("unexpected native release package")
    if fields["campaign"][_CHECKPOINT] != _chain(fields)["checkpoint"].key:
        raise ParityMismatch("inconsistent release checkpoint")
    if measurement in ("5", "6") and descriptor == _INSTALLED:
        # The stack envelope and gem5 console updates have no consumers
        # in this QEMU register control. Its template has no fim.yaml.
        # Version 6 reads DW_OP_addr in 32-bit ELFs; this control's mmult
        # is a 64-bit ELF, whose variables read as under version 5.
        del fields["golden"]["contract", "fim.yaml"]
        fields["golden"][_VERSION] = measurement
        fields["golden"][_SIM] = fields["checkpoint"][_SIM] = _native(descriptor)
        fields["campaign"]["injection_plan", "sampling_with_replacement"] = "true"
    elif measurement != "3" or descriptor != _RELEASE:
        raise ParityMismatch("unsupported QEMU control format")
    return _chain(fields)


def _verify_parameters(parameters, reference, width, version):
    """Bind the run's explicit settings to the release control, including types."""
    plan = {f.name: f.value for f in reference["campaign"].fingerprints
            if f.category == "injection_plan"}
    plan["injection_mode"] = reference["golden"].value_of("execution_setup", "injection_mode")
    # 64 bits and replacement were implicit in the original default plan.
    plan.setdefault("bit_width", setting_value(width))
    plan.setdefault("sampling_with_replacement", "true")
    required = {"seed", "num_injections", "fault_model", "injection_mode", "target_types",
                "target_registers", "bit_width", "timeout"}
    if version != "3":
        required.add("sampling_with_replacement")
    for key in sorted(required | set(parameters)):
        if key in {"campaign_name", "board_spec"}:
            if not isinstance(parameters[key], str):
                raise ValueError(f"wrong {key}")
            continue
        if key not in plan or key not in parameters or setting_value(parameters[key]) != plan[key]:
            raise ValueError(f"wrong {key}")


def verify_inputs(artifacts, width, release_key, parameters):
    """Check all four complete records against an independently derived reference."""
    original = control_inputs(width)
    if original["campaign"].key != release_key:
        raise ParityMismatch("input fixture does not reproduce the original release key")
    try:
        records = artifacts["records"]
        if set(records) != set(_PARENTS):
            raise ValueError("unexpected record set")
        golden = InputRecord.from_dict(records["golden"])
        version = golden.value_of(*_VERSION)
        descriptor = _INSTALLED if version in ("5", "6") else _RELEASE
        expected = control_inputs(width, measurement=version, descriptor=descriptor)
        _verify_parameters(parameters, expected, width, version)
        for kind, control in expected.items():
            raw = records[kind]
            actual = InputRecord.from_dict(raw)
            if (actual.artifact_kind != kind or len(raw["fingerprints"]) != len(actual.fingerprints)
                    or actual != control or raw["record_key_full"] != control.key_full
                    or artifacts[kind + "_key"] != control.key):
                raise ValueError(f"{kind} record or digest")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ParityMismatch(f"campaign inputs differ from the {width}-bit control: {exc}") from exc
