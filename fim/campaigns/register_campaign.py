# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Register fault injection campaign.

This module implements fault injection into CPU registers.
RegisterCampaign extends BaseCampaign to test software resilience against
register corruption from radiation-induced Single Event Upsets (SEUs).

Supports multiple architectures (register sets follow SOFIA convention):
  - RISC-V:  x1-x31 (ABI: ra, sp, a0-a7, s0-s11, t0-t6)
  - AArch64: x0-x30 (ABI: x0-x7 args, x8 indirect result, x9-x15 temp, x19-x28 callee-saved)
  - AArch32: r0-r12, sp, lr
"""

import os
import re
import subprocess
from typing import Any, List, Tuple, Optional

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError
from fim.core.fault_models import FaultModel, FaultWidthError, check_fault_bits
from fim.core.gdb_controller import GDBError


# Register autodetect: disassemble the ELF and keep the distinct ABI register
# names that actually appear. _GPR_REGEX covers every integer general-purpose
# register, NOT just the computation classes: the call/computation registers
# (a0-a7, s0-s11, t0-t6) AND the control/pointer registers (ra, sp, gp, tp,
# fp). Whether flipping ra/sp tends to crash rather than SDC is the study
# designer's concern, not the framework's -- the framework's job is to support
# targeting any GPR. (SOFIA's original REGEX kept only a/s/t; we widen it on
# purpose so 'auto' covers the full GPR file.)
# The float regex covers the matching float ABI classes.
_GPR_REGEX = re.compile(
    r"\b(a[0-7]|s[0-9]|s1[01]|t[0-6]|ra|sp|gp|tp|fp)\b"
)
_FLOAT_REG_REGEX = re.compile(r"\b(fa[0-7]|fs[0-9]|fs1[01]|ft[0-9]|ft1[01])\b")
# The Arm files, as GNU objdump prints them. An AArch64 w register is the low
# half of its x register, and b/h/s/d/q name parts of one v register. No xzr
# (it holds nothing) and no AArch64 sp (not a target there, see ARCH_REGISTERS).
_A64_GPR_REGEX = re.compile(r"\b[xw]([0-9]|[12][0-9]|30)\b")
_A64_FLOAT_REGEX = re.compile(r"\b[vbhsdq]([0-9]|[12][0-9]|3[01])\b")
_ARM_GPR_REGEX = re.compile(r"\b(r[0-9]|r1[0-2]|sl|fp|ip|sp|lr)\b")
_ARM_GPR_NAMES = {"sl": "r10", "fp": "r11", "ip": "r12"}


def _registers_in(text: str, arch: str, include_int: bool, include_floats: bool) -> set[str]:
    """The register names of `arch` a disassembly uses."""
    from fim.campaigns.base_campaign import CampaignSetupError
    found: set[str] = set()
    if arch == "aarch64":
        if include_int:
            found.update(f"x{n}" for n in _A64_GPR_REGEX.findall(text))
        if include_floats:
            found.update(f"v{n}" for n in _A64_FLOAT_REGEX.findall(text))
    elif arch == "arm":
        if include_floats:
            raise CampaignSetupError(
                "include_floats: true: floating-point registers are not a target on arm. "
                "Remove it.")
        if include_int:
            found.update(_ARM_GPR_NAMES.get(n, n) for n in _ARM_GPR_REGEX.findall(text))
    else:
        if include_int:
            found.update(_GPR_REGEX.findall(text))
        if include_floats:
            found.update(_FLOAT_REG_REGEX.findall(text))
    return found


def _effective_fault_width(config_width: int, controller_bits: Optional[int]) -> int:
    """Resolve the fault-model width for a register injection.

    The config-declared bit_width stays authoritative when it is the narrower
    of the two; the target's effective XLEN (from the GDB controller) caps it
    so a W=32 hart never draws or writes a bit >= W. RISC-V spec: at
    XLEN=32 a GPR is a 32-bit value sign-extended to 64, so wider faults
    would be silently truncated by the gdbstub and misclassified as masked.

    fault_models itself stays width-agnostic: the
    CALLER passes the resolved width.
    """
    if controller_bits is None:
        return config_width
    return min(config_width, controller_bits)


def _objdump_path_from_profile(profile: dict) -> Optional[str]:
    """Derive the toolchain objdump from a toolchains.json profile.

    The profile carries gdb_path; objdump lives in the same bindir with the
    same target triple, so swap the trailing `-gdb`/`gdb` for `-objdump`.
    An explicit `objdump_path` in the profile wins if present.
    """
    explicit = profile.get("objdump_path")
    if explicit:
        return explicit
    gdb_path = profile.get("gdb_path")
    if not gdb_path:
        return None
    if gdb_path.endswith("-gdb"):
        return gdb_path[: -len("-gdb")] + "-objdump"
    if gdb_path.endswith("gdb"):
        return gdb_path[: -len("gdb")] + "objdump"
    return None


# The architecture a cross binutils name begins with (aarch64-linux-gnu-objdump).
_TRIPLE_ARCH = re.compile(r"(riscv|aarch64|arm)[a-z0-9]*-")


def package_objdump(declared: Any, arch: str) -> Optional[str]:
    """The objdump a simulator package gives for an architecture, or None.

    `declared` is runtime.<form>.tools.objdump of its manifest: a mapping by
    architecture, or one name for the package. A single cross objdump
    (riscv64-unknown-elf-objdump) reads the ELFs of its own architecture
    only; one whose name states none (llvm-objdump) is taken for all."""
    if isinstance(declared, dict):
        return declared.get(arch) or None
    if not declared:
        return None
    stated = _TRIPLE_ARCH.match(os.path.basename(str(declared)))
    if stated and not arch.startswith(stated.group(1)):
        return None
    return str(declared)


def extract_used_registers(
    elf_path: str,
    objdump_path: str,
    include_int: bool = True,
    include_floats: bool = False,
    docker_image: Optional[str] = None,
    arch: str = "riscv64",
) -> list[str]:
    """Return the distinct register names used in an ELF's disassembly.

    SOFIA-equivalent of `objdump -d ELF | grep -oE REGEX | sort -u`. Returns
    ABI names (a0, fa0, ...) which the campaign normalizer maps to canonical
    xN/fN. Raises CampaignSetupError on objdump failure or an empty result.
    """
    from fim.campaigns.base_campaign import CampaignSetupError

    # Under the docker form objdump_path names a binary inside the
    # simulator image (which ships the cross-target one), so the ELF is
    # mounted at its own absolute path and read there. One-shot capture,
    # no ports: nothing else about the call changes.
    if docker_image:
        abs_elf = os.path.abspath(elf_path)
        argv = ["docker", "run", "--rm",
                "-v", f"{abs_elf}:{abs_elf}",
                docker_image, objdump_path, "-d", abs_elf]
    else:
        argv = [objdump_path, "-d", elf_path]

    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        raise CampaignSetupError(
            f"objdump not found at '{objdump_path}'. Set objdump_path in the "
            "toolchain profile or list registers explicitly instead of 'auto'."
        )
    except subprocess.CalledProcessError as exc:
        raise CampaignSetupError(
            f"objdump failed on {elf_path}: {exc.stderr.strip() or exc}"
        )

    found = _registers_in(proc.stdout, arch, include_int, include_floats)

    if not found:
        raise CampaignSetupError(
            f"target_registers: auto found no matching registers in {elf_path} "
            f"(include_int={include_int}, include_floats={include_floats})."
        )

    # Stable order: sorted by ABI class then index, for reproducible faultlists.
    return sorted(found, key=_abi_sort_key)


def _abi_sort_key(name: str) -> tuple:
    """Sort ABI register names by class (a,s,t,fa,fs,ft) then numeric index."""
    m = re.match(r"([a-z]+)(\d+)", name)
    if not m:
        return (name, 0)
    return (m.group(1), int(m.group(2)))


# ─── Per-architecture register definitions (following SOFIA config.bin) ───

ARCH_REGISTERS = {
    'riscv64': {
        'valid': [f'x{i}' for i in range(1, 32)]     # x1-x31 (x0 hardwired to 0)
               + [f'f{i}' for i in range(0, 32)],     # f0-f31 (float/double)
        'aliases': {
            'ra': 'x1', 'sp': 'x2', 'gp': 'x3', 'tp': 'x4',
            'fp': 'x8', 's0': 'x8', 's1': 'x9',
            't0': 'x5', 't1': 'x6', 't2': 'x7',
            'a0': 'x10', 'a1': 'x11', 'a2': 'x12', 'a3': 'x13',
            'a4': 'x14', 'a5': 'x15', 'a6': 'x16', 'a7': 'x17',
            's2': 'x18', 's3': 'x19', 's4': 'x20', 's5': 'x21',
            's6': 'x22', 's7': 'x23', 's8': 'x24', 's9': 'x25',
            's10': 'x26', 's11': 'x27',
            't3': 'x28', 't4': 'x29', 't5': 'x30', 't6': 'x31',
            # Float ABI aliases → f-number
            'ft0': 'f0', 'ft1': 'f1', 'ft2': 'f2', 'ft3': 'f3',
            'ft4': 'f4', 'ft5': 'f5', 'ft6': 'f6', 'ft7': 'f7',
            'fs0': 'f8', 'fs1': 'f9',
            'fa0': 'f10', 'fa1': 'f11', 'fa2': 'f12', 'fa3': 'f13',
            'fa4': 'f14', 'fa5': 'f15', 'fa6': 'f16', 'fa7': 'f17',
            'fs2': 'f18', 'fs3': 'f19', 'fs4': 'f20', 'fs5': 'f21',
            'fs6': 'f22', 'fs7': 'f23', 'fs8': 'f24', 'fs9': 'f25',
            'fs10': 'f26', 'fs11': 'f27',
            'ft8': 'f28', 'ft9': 'f29', 'ft10': 'f30', 'ft11': 'f31',
        },
        'zero': 'x0',
        'bit_width': 64,
        # Special (non-GPR) registers a study may target explicitly. pc is the
        # program counter -- not part of the x0-x31 integer file, so it never
        # appears in 'auto' autodetect; you must name it. The gdb controller
        # already supports writing it. Flipping pc derails control flow (mostly
        # TIMEOUT/CRASH); that's the study designer's call, not ours.
        'special': ['pc'],
        # Default target set: all GP except zero, gp, tp (matches SOFIA)
        'default_targets': ['a0', 'a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7',
                            's0', 's1', 's2', 's3', 's4', 's5', 's6', 's7',
                            's8', 's9', 's10', 's11',
                            't0', 't1', 't2', 't3', 't4', 't5', 't6'],
    },
    'aarch64': {
        'valid': [f'x{i}' for i in range(0, 31)]     # x0-x30 (xzr is separate)
               + [f'v{i}' for i in range(0, 32)],     # v0-v31 (SIMD/float)
        'aliases': {
            'fp': 'x29', 'lr': 'x30',
            # d-register aliases for v-registers (64-bit view)
            **{f'd{i}': f'v{i}' for i in range(32)},
        },
        'zero': None,  # xzr is not x0 on AArch64
        'bit_width': 64,
        'special': ['pc'],
        # Default target set: x0-x15 (args + temps, most compiler-used)
        'default_targets': [f'x{i}' for i in range(0, 16)],
    },
    'arm': {
        'valid': [f'r{i}' for i in range(0, 13)] + ['sp', 'lr'],
        'aliases': {
            'fp': 'r11',
        },
        'zero': None,
        'bit_width': 32,
        'special': ['pc'],
        'default_targets': [f'r{i}' for i in range(0, 13)],
    },
}

def canonical_register(name: str, arch: str = 'riscv64') -> str:
    """The canonical name of a register for `arch` (an ABI alias becomes
    its x/f/v/r name), by ARCH_REGISTERS. Raises ValueError for a name the
    architecture does not have."""
    regs = ARCH_REGISTERS.get(arch)
    if regs is None:
        raise ValueError(f"unknown architecture {arch!r}")
    n = str(name).strip().lower()
    if n == 'zero' and regs.get('zero'):
        return regs['zero']
    n = regs['aliases'].get(n, n)
    if n in regs['valid'] or n == regs.get('zero') or n in regs.get('special', []):
        return n
    raise ValueError(f"{name!r} is not a {arch} register")


# Module-level RISC-V 64 register tables (importable without an arch)
VALID_REGISTERS = ARCH_REGISTERS['riscv64']['valid']
REGISTER_ALIASES = ARCH_REGISTERS['riscv64']['aliases']


class RegisterCampaign(BaseCampaign):
    """
    Fault injection campaign targeting CPU registers.

    This campaign injects faults into RISC-V general-purpose registers (x1-x31)
    to evaluate software resilience to register corruption. The target registers
    are configurable via the campaign YAML configuration.

    Configuration:
        target_registers: List of register names to target (e.g., ['x10', 'x11', 'ra'])
        bit_width: Register bit width in bits (default: 64 for RISC-V64)

    Example:
        >>> campaign = RegisterCampaign("config.yaml")
        >>> results = campaign.run()
        >>> for result in results:
        ...     print(f"Injected into {result.target_name}: {result.outcome}")
    """

    def __init__(self, config_path: str, options=None):
        """
        Initialize register fault injection campaign.

        Args:
            config_path: Path to YAML configuration file.

        Raises:
            CampaignSetupError: If configuration is invalid.
        """
        super().__init__(config_path, options)

        # Automatic register selection disassembles the ELF, a Build output
        # that setup() resolves (`hfim run` passes no elf_path in the
        # config). Both auto forms wait for it; an explicit list is checked
        # here.
        self._target_registers_cache: Optional[list[str]] = None
        if not self._auto_registers_requested():
            _ = self._target_registers   # validate an explicit list eagerly

    def _auto_registers_requested(self) -> bool:
        """True for `auto_registers: true` and for `target_registers: auto`."""
        if self.fault_plan.auto_registers:
            return True
        return str(self.fault_plan.target_registers or '').strip().lower() == "auto"

    def _resolved_elf_path(self) -> Optional[str]:
        """The ELF of this campaign: the config's elf_path, else the one setup() resolved."""
        return self.fault_plan.elf_path or getattr(self, "elf_path", None)

    def _detect_arch(self) -> str:
        """Detect ELF architecture to select correct register set."""
        try:
            from fim.utils.elf_parser import detect_elf_arch
            elf_path = self._resolved_elf_path()
            if not elf_path:
                return 'riscv64'
            arch = detect_elf_arch(elf_path)
            return arch.get('name', 'riscv64')
        except Exception:
            return 'riscv64'

    def _refuse_unsupported_targets(self) -> None:
        from fim.campaigns.base_campaign import CampaignSetupError
        from fim.utils.gdb_floats import GDB_BACKENDS, float_target_refusal

        if self.campaign_spec.backend not in GDB_BACKENDS:
            return
        refusal = float_target_refusal(
            self._detect_arch(), self.fault_plan.target_registers,
            include_floats=self._auto_registers_requested() and self.fault_plan.include_floats)
        if refusal:
            raise CampaignSetupError(refusal)

    def _autodetect_registers(self, arch: str) -> list[str]:
        """Extract the register set from the ELF (target_registers: auto)."""
        from fim.campaigns.base_campaign import CampaignSetupError
        from fim.utils.elf_parser import detect_elf_arch

        elf_path = self._resolved_elf_path()
        if not elf_path:
            raise CampaignSetupError(
                "auto_registers needs the campaign's ELF to disassemble; it is "
                "known once the campaign is set up (setup() resolves it)"
            )

        # A resolved simulator package ships the cross-target objdump and
        # outranks the toolchains profile, which names host paths: under
        # the docker form those do not exist here, and this raised
        # "Cannot resolve objdump" on a campaign that was perfectly
        # runnable. setup() resolved the package already.
        # Only under the docker form: there the toolchains profile names
        # host binaries that are not present, which is the actual failure.
        # Natively the profile is right and is what the server uses
        # (toolchains.remote.json -> the XuanTie bindir), so a manifest
        # entry must not displace a path that works.
        docker_image = getattr(self, "_qemu_docker_image", None)
        if docker_image:
            objdump_path = package_objdump(getattr(self, "_qemu_objdump_override", None), arch)
            if not objdump_path:
                sim = getattr(self, "_qemu_sim", None)
                raise CampaignSetupError(
                    f"auto_registers needs an objdump that reads {arch}, and the docker form of "
                    f"the simulator package{f' {sim.name}@{sim.version}' if sim else ''} gives none "
                    f"(runtime.docker.tools.objdump in its manifest). List the registers in "
                    f"target_registers instead of auto_registers, or run the native form."
                )
        else:
            profile = detect_elf_arch(elf_path)
            objdump_path = _objdump_path_from_profile(profile)
        if not objdump_path:
            raise CampaignSetupError(
                "Cannot resolve objdump for target_registers: auto. Add "
                "objdump_path (or gdb_path) to the toolchain profile."
            )

        include_int = self.fault_plan.include_int
        include_floats = self.fault_plan.include_floats
        regs = extract_used_registers(
            elf_path, objdump_path,
            include_int=include_int, include_floats=include_floats,
            docker_image=docker_image, arch=arch,
        )
        self.logger.info(
            f"Autodetected {len(regs)} registers from {elf_path} "
            f"(int={include_int}, float={include_floats}): {', '.join(regs)}"
        )
        return regs

    @property
    def _target_registers(self) -> list[str]:
        """The register set to inject into, resolved once on first use."""
        if self._target_registers_cache is None:
            self._target_registers_cache = self._validate_target_registers()
            self.logger.info(
                f"Target registers: {', '.join(self._target_registers_cache)} "
                f"({len(self._target_registers_cache)} total)"
            )
        return self._target_registers_cache

    def _validate_target_registers(self) -> list[str]:
        """
        Validate and normalize target register names from config.

        Auto-detects architecture from ELF to use the correct register set.
        Converts register aliases to canonical names per architecture.

        Returns:
            List of normalized register names.

        Raises:
            CampaignSetupError: If no registers configured or invalid register names.
        """
        from fim.campaigns.base_campaign import CampaignSetupError

        # An RTL design names its own state elements (reg_pc, cpuregs[10]),
        # in target_elements (fault: flop), and the ISA registers it holds
        # in target_registers; the RTL controller checks them against the
        # design's target list.
        if self.campaign_spec.backend == "rtl":
            if "flop" in self.campaign_spec.target_types:
                from fim.core.rtl_view import rtl_view
                return list(rtl_view(self.config).target_elements)
            # A cache campaign names its family; the controller picks the
            # memories the package tags with it.
            caches = [t for t in self.campaign_spec.target_types if t.startswith("cache_")]
            if caches:
                return caches
            regs = self.fault_plan.target_registers
            regs = [regs] if isinstance(regs, str) else list(regs or [])
            # As xN, once each and in order, as the list QEMU draws from:
            # injection_mode: breakpoint draws the register here
            # (FaultlistBuilder), so one seed names the same registers on
            # both backends. The RTL controller checks the names.
            from fim.core.rtl_plan import register_name
            out = []
            for r in (register_name(str(r)) or str(r) for r in regs):
                if r not in out:
                    out.append(r)
            return out

        self._refuse_unsupported_targets()
        arch = self._detect_arch()
        arch_regs = ARCH_REGISTERS.get(arch, ARCH_REGISTERS['riscv64'])
        valid = arch_regs['valid']
        aliases = arch_regs['aliases']
        zero_reg = arch_regs.get('zero')
        special = arch_regs.get('special', [])  # pc and other non-GPR targets

        self.logger.debug(f"Register validation for arch: {arch} ({len(valid)} valid registers)")

        target_registers = self.fault_plan.target_registers

        # Three accepted shapes for selecting registers:
        #   1. explicit list           -> target_registers: [a1, pc, t0]
        #   2. autodetect + extras      -> auto_registers: true   (top-level)
        #                                  target_registers: [pc]   (optional)
        #   3. autodetect string        -> target_registers: auto   (older form)
        #
        # auto_registers: true builds the SOFIA-style ELF-disassembly pool and
        # UNIONS it with whatever is listed in target_registers. So
        # target_registers is "always-included extras" and auto_registers
        # decides whether the autodetected GPR pool is added on top.
        # include_int/include_floats tune the auto pool only; with no
        # auto_registers and an explicit list they are meaningless and
        # warned-ignored.
        auto_flag = self.fault_plan.auto_registers

        # target_registers: auto (the string) works, but nudge
        # toward the auto_registers: true directive so the string never reads
        # like a register name.
        if isinstance(target_registers, str) and target_registers.lower() == 'auto':
            self.logger.warning(
                "target_registers: auto (string) is an older form; use the "
                "top-level 'auto_registers: true' directive instead "
                "(optionally with target_registers: [..] for extras)."
            )
            auto_flag = True
            target_registers = []

        if auto_flag:
            auto_pool = self._autodetect_registers(arch)
            extras = target_registers if isinstance(target_registers, list) else []
            # union: autodetected pool first, then any extras not already in it
            seen = set(auto_pool)
            target_registers = list(auto_pool) + [r for r in extras if r not in seen]
        # include_int/include_floats with an explicit list (no auto): the
        # Resolver warns and drops them.

        # Opt-in for hardwired-zero register targeting.
        # The architectural read of x0 always returns 0, so injecting a flip
        # MUST classify as masked - that's the test. Default refuses the
        # zero register because targeting it in a normal campaign is almost
        # always a config bug; only set this when the test explicitly wants
        # to prove the masking property.
        allow_zero_register = self.fault_plan.allow_zero_register

        if not target_registers:
            raise CampaignSetupError(
                "No target registers configured. Add 'target_registers' list to config."
            )

        if not isinstance(target_registers, list):
            raise CampaignSetupError(
                f"'target_registers' must be a list, got {type(target_registers).__name__}"
            )

        # Normalize register names (convert aliases to canonical names)
        normalized = []
        for reg in target_registers:
            if not isinstance(reg, str):
                raise CampaignSetupError(
                    f"Invalid register name: {reg} (must be string)"
                )

            reg_lower = reg.lower()

            # Reject the hardwired-zero register (unless explicitly opted in)
            if not allow_zero_register:
                if zero_reg and reg_lower == zero_reg:
                    raise CampaignSetupError(
                        f"Cannot target {reg} register (hardwired to 0 on {arch}). "
                        "Set allow_zero_register: true in the campaign to opt in "
                        "(use only for masking-property tests)."
                    )
                if reg_lower == 'zero':
                    raise CampaignSetupError(
                        f"Cannot target zero register (hardwired to 0 on {arch}). "
                        "Set allow_zero_register: true in the campaign to opt in."
                    )

            # Convert alias to canonical name if needed
            if reg_lower in aliases:
                canonical = aliases[reg_lower]
                self.logger.debug(f"Normalized register alias: {reg} -> {canonical}")
                normalized.append(canonical)
            elif reg_lower in valid:
                normalized.append(reg_lower)
            elif reg_lower in special:
                # Non-GPR special register (e.g. pc). Canonical name is the
                # name itself; the gdb controller writes it directly. Kept out
                # of `valid` so it never enters auto autodetect -- explicit only.
                normalized.append(reg_lower)
            elif allow_zero_register and zero_reg and reg_lower == zero_reg:
                # x0 isn't in the `valid` set because targeting it is
                # almost always a config bug. With allow_zero_register
                # opted in, accept it as a canonical name.
                normalized.append(reg_lower)
            else:
                special_hint = f"; special: {', '.join(special)}" if special else ""
                raise CampaignSetupError(
                    f"Invalid register '{reg}' for {arch}. "
                    f"Valid: {', '.join(valid[:5])}... or aliases: "
                    f"{', '.join(list(aliases.keys())[:5])}...{special_hint}"
                )

        # Remove duplicates while preserving order
        seen = set()
        unique_normalized = []
        for reg in normalized:
            if reg not in seen:
                seen.add(reg)
                unique_normalized.append(reg)

        if len(unique_normalized) != len(normalized):
            self.logger.debug(
                f"Removed {len(normalized) - len(unique_normalized)} duplicate registers"
            )

        return unique_normalized

    def _select_injection_target(self) -> Tuple[str, str]:
        """
        Select a random register from configured target list.

        Uses the campaign's PRNG to select a register, ensuring reproducibility
        with the same seed.

        Returns:
            Tuple of ("register", register_name).
            Example: ("register", "x10")
        """
        register_name = self.prng.choice(self._target_registers)
        return ("register", register_name)

    def _register_storage_bits(self, target: str) -> Optional[int]:
        """Architectural width of `target`: FLEN for an FP register the
        controller writes as raw bits, XLEN otherwise. None for offline
        mocks that expose neither."""
        gdb = self.gdb
        # Only trust real containers: an offline Mock answers every
        # attribute with another Mock.
        fp_regs = getattr(gdb, "_float_registers", None)
        raw_arches = getattr(gdb, "_FP_RAW_ARCHES", None)
        is_fp = (
            isinstance(fp_regs, (set, frozenset, list, tuple, dict))
            and isinstance(raw_arches, (set, frozenset, list, tuple, dict))
            and target.lower() in fp_regs
            and getattr(gdb, "arch", None) in raw_arches
        )
        bits_fn = getattr(gdb, "_fp_reg_bits" if is_fp else "_effective_arch_bits", None)
        if not callable(bits_fn):
            return None
        try:
            return int(bits_fn())
        except (TypeError, ValueError):
            return None

    def inject_fault(
        self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None,
        bit_positions: Optional[List[int]] = None,
    ) -> Tuple[int, int, int]:
        """
        Inject fault into specified register.

        Reads the current register value, applies the fault model, and writes
        the faulty value back to the register.

        Args:
            target: Register name (e.g., "x10", "x1").
            fault_model: Fault model to apply (SingleBitFlip, StuckAt, etc.).
            bit_position: Optional pre-specified bit position for fault injection.
                         If None, the fault model chooses a random bit.

        Returns:
            Tuple of (original_value, faulty_value, bit_position).

        Raises:
            CampaignExecutionError: If register read/write fails.
        """
        # Each bit of a fault once (fault_models.check_fault_bits): a bit
        # named twice would be flipped twice and cancel.
        if bit_positions:
            try:
                check_fault_bits(bit_positions, None, f"register {target}")
            except FaultWidthError as e:
                raise CampaignExecutionError(
                    f"Register fault at {target} not injected (infrastructure failure): {e}")
        try:
            # Breakpoint mode on several harts: which hart arrived, before
            # the selection below moves GDB to target_core.
            # Only a campaign that opts into the arrival columns asks GDB
            # (fim/campaigns/arrivals.py): any other runs as in 1.25.x.
            from fim.campaigns.base_campaign import _reports_arrivals
            if (self.fault_plan.num_cores > 1 and self.clock.injection_mode == "breakpoint"
                    and _reports_arrivals(self)):
                self._record_arrival()
            # On a multicore campaign, scope the injection to
            # target_core before reading/writing (no-op single-core).
            self._select_target_hart()
            # On a multicore campaign, where the injected hart was: the stop
            # is taken on whichever hart reached the drawn point, the flip
            # lands on target_core, which may be somewhere else entirely.
            if self.fault_plan.num_cores > 1:
                try:
                    self._last_target_pc = self.gdb.get_pc()
                except GDBError:
                    self._last_target_pc = None
                # target_core: arriving: the selected hart must be the one at
                # the point, read before anything is written.
                if self._arriving():
                    self._check_arriving_pc()

            # Read original register value
            self.logger.debug(f"Reading register: {target}")
            original_value = self.gdb.read_register(target)
            self.logger.debug(f"Register {target} = 0x{original_value:016x}")

            # Apply fault model with optional bit_position.
            # Cap the drawn width at the target's effective
            # XLEN so a 32-bit-context hart never sees a bit >= W. Only real
            # GDBController instances expose _effective_arch_bits(); offline
            # mocks keep the config-declared width (unchanged behavior).
            controller_bits = self._register_storage_bits(target)
            bit_width = _effective_fault_width(
                self.fault_plan.bit_width if self.fault_plan.bit_width_stated else 64,
                controller_bits
            )
            faulty_value = original_value
            actual_bit_position = None
            # Multi-bit faults apply every drawn bit to the same read value,
            # so the write carries all of them at once.
            for pos in (bit_positions or [bit_position]):
                faulty_value, applied = fault_model.inject(
                    faulty_value, bit_width=bit_width, bit_position=pos
                )
                if actual_bit_position is None:
                    actual_bit_position = applied
            # The fault model leaves bits above bit_width alone; the
            # register itself is controller_bits wide (XLEN, or FLEN for an
            # FP register), and a value read back sign-extended past that is
            # what the gdbstub expects to be trimmed.
            if controller_bits is not None:
                faulty_value &= (1 << controller_bits) - 1
            self.logger.debug(
                f"Fault: 0x{original_value:016x} -> 0x{faulty_value:016x} "
                f"(bit {actual_bit_position})"
            )

            # Write faulty value to register
            self.gdb.write_register(target, faulty_value)
            self.logger.debug(f"Wrote faulty value to {target}")

            # Verify write (optional sanity check)
            if self.fault_plan.verify_injection:
                readback = self.gdb.read_register(target)
                if readback != faulty_value:
                    raise CampaignExecutionError(
                        f"Injection verification failed for {target} (infrastructure failure): "
                        f"expected 0x{faulty_value:016x}, got 0x{readback:016x}. "
                        f"Fault was never written to hardware."
                    )

            return (original_value, faulty_value, actual_bit_position)

        except CampaignExecutionError:
            raise
        except GDBError as e:
            raise CampaignExecutionError(
                f"Failed to inject fault into register {target}: {e}"
            )
        except Exception as e:
            raise CampaignExecutionError(
                f"Unexpected error during fault injection: {e}"
            )
