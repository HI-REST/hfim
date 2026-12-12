# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""checkpoint: config family - parsing and validation.

Implements the config surface of the warm-restart checkpoint:

    checkpoint:
      anchor: fim_init | {symbol: main, offset: 0x50} | "0x800002a4"
      restore: per_injection          # only v1 policy
      recycle_every: 0                # instance lifetime valve

checkpoint_locations: [X] is an exact alias of
checkpoint: {anchor: X}. A snapshot is restored only into a campaign whose
Golden and Checkpoint Settings match its Checkpoint Record (see
fim.core.artifacts StalenessService.verify_checkpoint): restoring a snapshot
taken from a different build silently runs OLD code.
"""


from typing import Any, Dict, Optional

from fim.utils.logger import get_logger

logger = get_logger("fim.core.checkpoint_policy")


class CheckpointConfigError(Exception):
    """checkpoint block user error: raised at setup, never mid-campaign."""


def parse_checkpoint_config(config: Dict[str, Any], elf_parser,
                            log=None) -> Optional[Dict[str, Any]]:
    """Validate the checkpoint family and resolve the anchor.

    Returns None when no checkpoint is configured (parity: reboot path).
    Returns {anchor_addr, anchor_label, recycle_every} otherwise.
    """
    log = log or logger
    from fim.campaigns.campaign_view import campaign_spec
    from fim.core.clock_view import injection_clock
    spec, clock = campaign_spec(config), injection_clock(config)
    block = spec.checkpoint
    legacy = list(spec.checkpoint_locations)

    if block is not None and legacy:
        raise CheckpointConfigError(
            "checkpoint_locations AND a checkpoint block are both set: they "
            "are one authority written twice (the list is an alias "
            "of checkpoint: {anchor: <name>})")

    if block is None and legacy:
        # exact alias: checkpoint_locations: [X] == checkpoint {anchor: X}
        # The list keeps its own semantics (soft bps, icount flow untouched):
        # the checkpoint_locations machinery handles it; nothing to do here.
        return None

    if block is None:
        return None

    if not isinstance(block, dict):
        raise CheckpointConfigError(
            "checkpoint must be a mapping (anchor/restore/recycle_every)")
    unknown = set(block) - {"anchor", "restore", "recycle_every"}
    if unknown:
        raise CheckpointConfigError(
            f"checkpoint: unknown option(s) {sorted(unknown)}; valid: "
            f"['anchor', 'restore', 'recycle_every']")

    # -- validation matrix: mode / backend / breakpoint_kind ---------------
    mode = clock.injection_mode
    if mode != "breakpoint":
        raise CheckpointConfigError(
            f"checkpoint pairs with the (PC, K) clock only: "
            f"injection_mode must be 'breakpoint', got '{mode}'")
    if spec.backend != "qemu":
        raise CheckpointConfigError(
            "checkpoint is QEMU QMP machinery (savevm/loadvm); not available "
            "on this backend")
    if clock.breakpoint_kind == "soft":
        raise CheckpointConfigError(
            "breakpoint_kind: soft under a checkpoint block is the bug class "
            "hardware breakpoints removed (an ebreak patch inside a snapshot "
            "replays forever); there is no opt back in")

    # -- restore policy ----------------------------------------------------
    restore = block.get("restore", "per_injection")
    if restore != "per_injection":
        raise CheckpointConfigError(
            f"checkpoint.restore: only 'per_injection' exists in v1, got "
            f"{restore!r}")

    # -- recycle valve -----------------------------------------------------
    recycle = block.get("recycle_every", 0)
    if isinstance(recycle, bool) or not isinstance(recycle, int) or recycle < 0:
        raise CheckpointConfigError(
            f"checkpoint.recycle_every must be a non-negative integer, got "
            f"{recycle!r}")

    # -- anchor forms ------------------------------------------------------
    anchor = block.get("anchor")
    if anchor is None:
        raise CheckpointConfigError(
            "checkpoint.anchor is required (recommended: fim_init)")

    if isinstance(anchor, dict):
        unknown = set(anchor) - {"symbol", "offset"}
        if unknown or "symbol" not in anchor:
            raise CheckpointConfigError(
                f"checkpoint.anchor dict form is {{symbol, offset}}, got "
                f"{anchor!r}")
        try:
            base = elf_parser.get_symbol_address(anchor["symbol"])
        except Exception as e:
            raise CheckpointConfigError(
                f"checkpoint.anchor symbol {anchor['symbol']!r} not in ELF: {e}")
        off = anchor.get("offset", 0)
        if isinstance(off, str):
            off = int(off, 0)
        addr = base + off
        label = f"{anchor['symbol']}+{off:#x}" if off else anchor["symbol"]
    elif isinstance(anchor, str) and anchor.strip().lower().startswith("0x"):
        addr = int(anchor, 16)
        label = anchor.strip().lower()
        log.warning(
            "checkpoint.anchor uses a raw hex address (%s): it breaks on "
            "every recompile (the config-04 lesson); prefer {symbol, offset}",
            label)
    elif isinstance(anchor, str):
        try:
            addr = elf_parser.get_symbol_address(anchor)
        except Exception as e:
            raise CheckpointConfigError(
                f"checkpoint.anchor symbol {anchor!r} not in ELF: {e}")
        label = anchor
    else:
        raise CheckpointConfigError(
            f"checkpoint.anchor: unrecognized form {anchor!r}")

    return {"anchor_addr": addr, "anchor_label": label,
            "recycle_every": recycle}


# -- UART quiescence (serial_pty only) -------------------------------------

# The line status register of the 16550 UART a QEMU machine model has at a
# fixed address, by instruction set family and machine name: QEMU's RISC-V
# virt has a 16550 there, its ARM virt a PL011 elsewhere. Another board
# declares its own (board.yaml emulation.uart_lsr, fim.utils.board.uart_lsr).
UART_LSR = {("riscv", "virt"): 0x10000005}
LSR_DR = 0x01
LSR_THRE = 0x20


def _family(arch: str) -> str:
    arch = str(arch or "")
    return "riscv" if arch.startswith("riscv") else arch


def lsr_address(machine: str, declared: Optional[int] = None,
                arch: str = "riscv64") -> Optional[int]:
    """The address of the UART line status register to check: the board's
    declaration, else the one the QEMU machine model has for this
    architecture, else None. Machine options (`virt,aia=none`) do not
    change the model's UART."""
    if declared is not None:
        return declared
    base = str(machine or "").split(",", 1)[0].strip()
    return UART_LSR.get((_family(arch), base))


def check_quiescence(gdb, machine: str, log=None,
                     lsr_addr: Optional[int] = None,
                     arch: str = "riscv64") -> None:
    """Q1: RX FIFO empty (LSR.DR==0). Q2: TX idle (LSR.THRE==1).
    LSR reads are side-effect-free on the 16550 (unlike RBR).

    `lsr_addr` is the board's declared LSR address, if any. A machine with
    neither a declaration nor a known UART cannot be verified, and a
    snapshot that may freeze a byte in flight is refused rather than taken
    unchecked. A register that cannot be read is refused the same way."""
    log = log or logger
    lsr_addr = lsr_address(machine, lsr_addr, arch)
    if lsr_addr is None:
        raise CheckpointConfigError(
            f"quiescence check: HFIM knows no UART line status register for "
            f"the {arch} QEMU machine {machine!r}, so a serial_pty checkpoint "
            f"there cannot be verified. Declare the address of the board's "
            f"16550-compatible LSR as emulation.uart_lsr in its board.yaml, "
            f"or run the campaign without a checkpoint.")
    try:
        lsr = gdb.read_memory(lsr_addr, 1)[0]
    except Exception as e:
        raise CheckpointConfigError(
            f"quiescence check: cannot read the UART line status register at "
            f"{lsr_addr:#x} ({e}); the snapshot is not taken unverified. Check "
            f"emulation.uart_lsr in the board's board.yaml.") from e
    if lsr & LSR_DR:
        raise CheckpointConfigError(
            "quiescence Q1 failed: a byte sits unconsumed in the UART RX "
            "FIFO at the anchor. Data arrived before the anchor: the "
            "benchmark/feeder pair violates the 'no data before the anchor' "
            "placement contract. Never drained silently (that would alter "
            "golden semantics): move the anchor (fim_init placement) or fix "
            "the feeder.")
    if not (lsr & LSR_THRE):
        raise CheckpointConfigError(
            "quiescence Q2 failed: the UART transmitter is mid-transmission "
            "at the anchor; a snapshot here freezes it. Move the anchor.")
