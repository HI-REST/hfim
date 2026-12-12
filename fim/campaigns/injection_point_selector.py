# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
InjectionPointSelector: chooses WHERE a fault lands - an instruction
count (icount/timer/stepi modes) or a breakpoint address (breakpoint
mode) - plus the injection_pc_exclude machinery that filters the
breakpoint-mode address draw.

Extracted from BaseCampaign (second step of the SRP decomposition
started with FaultlistBuilder - see faultlist_builder.py's module
docstring for the rationale and the constraint this follows too: kept
as thin delegators on BaseCampaign with the SAME method names, because
tests across 6 files call these private methods directly).

Unlike FaultlistBuilder, this group's state is genuinely mutable across
a campaign's lifetime, not just read-only config: self.total_instructions/
self.fim_init_icount are populated by BaseCampaign.setup() AFTER this
selector could be constructed, self._explicit_icount_idx advances on
every call (injection_icounts cycling), and several "warn once" flags
(_icount_drift_warned, _pc_exclude_scope_warned, etc.) are set the first
time a warning fires. Rather than mirror each of these as a constructor
parameter (which would either go stale or require re-passing on every
call), this class takes a live reference to the owning campaign and
reads/writes the SAME attribute names on it that the original methods
did - the extraction changes where the code lives, not the shape of the
state it manages. A cleaner constructor-injected version of this class
is a follow-up, not part of this step.
"""
from typing import List, Tuple

from fim.campaigns.base_campaign import CampaignExecutionError, CampaignSetupError
from fim.utils.config import INJECTION_MODE_DEFAULT


class InjectionPointSelector:
    """Selects injection points (instruction counts or PC addresses) for
    a campaign. See the module docstring for why this holds a live
    campaign reference rather than copied config values.

    Args:
        campaign: the owning BaseCampaign instance.
    """

    @property
    def _plan(self):
        """The campaign's fault plan View; built from its
        configuration for a campaign object that does not carry one."""
        if self._plan_override is not None:
            return self._plan_override
        plan = getattr(self._campaign, "fault_plan", None)
        if plan is None:
            from fim.campaigns.fault_plan import fault_plan
            plan = fault_plan(getattr(self._campaign, "config", None) or {})
        return plan

    def __init__(self, campaign, plan=None):
        self._campaign = campaign
        # A caller that already holds the plan (the sampling report) passes
        # it, so both read the same configuration.
        self._plan_override = plan

    @property
    def _config(self):
        return self._campaign.config

    @property
    def _logger(self):
        return self._campaign.logger

    @property
    def _prng(self):
        return self._campaign.prng

    def select_point(self) -> int:
        """
        Select random injection point.

        For stepi/timer modes: returns instruction count.
        For breakpoint mode: returns random address within injection window.
        For icount mode: returns random instruction count from [fim_init_icount, total_instructions].

        Returns:
            Instruction count or memory address for injection.
        """
        c = self._campaign
        injection_mode = self._plan.injection_mode

        # Explicit injection points. Arm-based / paired
        # campaign designs (window-conditioned injections vs matched
        # controls) need exact, pre-computed icounts rather than uniform
        # draws. When the config carries `injection_icounts: [int, ...]`,
        # faultspecs consume the list IN ORDER (cycling when
        # num_injections exceeds its length); every other selection mode
        # is bypassed.
        explicit = self._plan.injection_icounts
        if explicit:
            idx = getattr(c, "_explicit_icount_idx", 0)
            c._explicit_icount_idx = idx + 1
            return int(explicit[idx % len(explicit)])

        if injection_mode == "breakpoint":
            return self.select_address()
        elif injection_mode == "icount":
            # icount mode: select instruction count from golden run data
            # Inject between fim_init (computation starts) and total (program ends)
            if c.total_instructions == 0:
                raise CampaignExecutionError(
                    "Icount mode requires instruction counts from golden run. "
                    "Ensure setup() loaded trace.json successfully."
                )
            # Use fim_init_icount as lower bound to avoid injecting during initialization
            min_instr = c.fim_init_icount
            max_instr = c.total_instructions
            # Absolute icount on serial-feeder benchmarks drifts with host
            # wall clock (measured 560K instr startup spread, 2.4% golden
            # wobble).
            # The golden-derived bounds do NOT transfer to the injection run.
            if self._plan.serial_pty and not getattr(c, '_icount_drift_warned', False):
                c._icount_drift_warned = True
                self._logger.warning(
                    "icount mode on a serial_pty benchmark: absolute icount "
                    "coordinates drift run-to-run with feeder wall time; "
                    "prefer injection_mode: breakpoint (deterministic (PC, "
                    "hit) clock).")
            return self._prng.randint(min_instr, max_instr)
        else:
            # stepi/timer modes: select instruction count
            min_instr = self._plan.min_instructions
            max_instr = self._plan.max_instructions

            # When the golden run harvested fim_init/fim_exit
            # committed-instruction counts via FIMController's PC probe,
            # prefer those over arbitrary numeric defaults. This bounds
            # the random draw to the workload's actual computation window
            # (excluding loader / libc init / atexit), which is what makes
            # memory injections actually land where the observable is
            # written. Without this, gem5 campaigns either over-sample
            # startup (small ceiling) or waste draws on teardown noise
            # (large ceiling).
            _sim = getattr(c, '_sim_controller', None)
            if (_sim is not None and _sim.derives_timer_window_from_probes
                    and c.fim_init_icount > 0
                    and c.total_instructions > c.fim_init_icount):
                if min_instr == 0:
                    min_instr = c.fim_init_icount
                if max_instr is None:
                    max_instr = c.total_instructions
                self._logger.debug(
                    "gem5 timer-mode window from probes: [%d, %d]",
                    min_instr, max_instr,
                )

            if max_instr is None:
                # When fim_init / fim_exit
                # markers are absent, the silicon-faithful interpretation is
                # "particle strikes happen uniformly across the entire
                # execution window." Use total_instructions from the golden
                # run when available - that matches the silicon exposure
                # window semantics.
                if c.total_instructions > 0:
                    max_instr = c.total_instructions
                    self._logger.info(
                        "Injection-window fallback: fim_init/fim_exit markers "
                        "absent or unfired; using golden-run total_instructions "
                        "(%d) as the upper bound. This matches silicon "
                        "exposure-window semantics.",
                        max_instr,
                    )
                else:
                    # Nothing to go on: no golden trace, no probes, no user
                    # override. Refuse to invent a magic number - any SDC
                    # rate from a "made-up window" campaign is silently
                    # biased and not silicon-comparable. Force the caller
                    # to provide signal.
                    raise CampaignSetupError(
                        "Cannot determine injection-window upper bound: "
                        "no golden-run total_instructions, no "
                        "fim_init/fim_exit probes, and no explicit "
                        "`max_instructions` in config. Choose one:\n"
                        "  1. Run the golden capture first so "
                        "trace.json carries total_instructions.\n"
                        "  2. Add fim_init() / fim_exit() markers to "
                        "the benchmark so the PC probe fires.\n"
                        "  3. Set `max_instructions: N` in fim.yaml "
                        "(explicit user opt-in; the responsibility for "
                        "the chosen N's silicon-faithfulness is on you)."
                    )

            return self._prng.randint(min_instr, max_instr)

    def warn_pc_exclude_scope(self) -> None:
        """injection_pc_exclude only shapes the RANDOM
        breakpoint-mode PC draw. Say so once, loudly, wherever a user could
        believe otherwise; never change behavior."""
        c = self._campaign
        if not self._plan.injection_pc_exclude:
            return
        if getattr(c, '_pc_exclude_scope_warned', False):
            return
        c._pc_exclude_scope_warned = True
        mode = self._plan.injection_mode
        if mode != 'breakpoint':
            self._logger.warning(
                "injection_pc_exclude has NO effect in injection_mode=%s: "
                "it only filters the breakpoint-mode PC draw. Startup/spin "
                "suppression is NOT active in this campaign.", mode)
        # The backend answers when it exists; before setup()
        # the dispatch name is all we have (anything but qemu has no gdb
        # breakpoint draw path today).
        _sim = getattr(c, '_sim_controller', None)
        _backend = self._plan.simulator_backend
        if _sim is not None:
            _unsupported, _name = (not _sim.supports_pc_exclude), _backend
        else:
            _unsupported, _name = (_backend != 'qemu'), _backend
        if _unsupported:
            self._logger.warning(
                "injection_pc_exclude has NO effect on the %s backend "
                "(no gdb breakpoint draw path).", _name)
        if self._plan.faultlist_csv:
            self._logger.info(
                "injection_pc_exclude does not filter faultlist_csv replay "
                "rows: the CSV is authoritative and replays history as-is.")

    def warn_explicit_pc_in_exclusion(self, addr: int, what: str) -> None:
        """Precedence rule: a PC the user named explicitly
        WINS over injection_pc_exclude (the list only shapes the random
        draw). Warn once per campaign when they overlap so the win is never
        silent."""
        c = self._campaign
        try:
            exclusions = self.pc_exclusions()
        except Exception:
            return
        if any(lo <= addr <= hi for lo, hi in exclusions):
            if not getattr(c, '_explicit_pc_overlap_warned', False):
                c._explicit_pc_overlap_warned = True
                self._logger.warning(
                    "%s (0x%x) lies inside an injection_pc_exclude range; "
                    "explicit PCs take precedence over the exclusion list "
                    "and WILL be used.", what, addr)

    def pc_exclusions(self) -> List[Tuple[int, int]]:
        """Resolve config `injection_pc_exclude` to [(lo, hi)] inclusive PC
        ranges. Entries are either raw range strings "0xA-0xB" or dicts
        {symbol: name, offset_start: int, offset_end: int} resolved against
        the ELF (rebuild-robust). Cached after first call. Absent/empty key
        returns [] and the draw is unfiltered."""
        c = self._campaign
        cached = getattr(c, '_pc_exclusions_cache', None)
        if cached is not None:
            return cached
        raw = self._plan.injection_pc_exclude or []
        ranges = []
        for entry in raw:
            try:
                if isinstance(entry, str):
                    lo_s, hi_s = entry.split('-', 1)
                    lo, hi = int(lo_s, 0), int(hi_s, 0)
                elif isinstance(entry, dict) and 'symbol' in entry:
                    base = c.elf_parser.get_symbol_address(entry['symbol'])
                    if 'offset_end' in entry:
                        lo = base + int(entry.get('offset_start', 0))
                        hi = base + int(entry['offset_end'])
                        # Offsets past the symbol's extent
                        # are legal (ranges are raw addresses) but usually a
                        # stale config; warn, do not block.
                        try:
                            _, sym_size, _ = c.elf_parser.get_object_symbol(
                                entry['symbol'])
                            if sym_size and int(entry['offset_end']) > sym_size:
                                self._logger.warning(
                                    "injection_pc_exclude: offset_end 0x%x is "
                                    "past the end of %s (size 0x%x); range "
                                    "kept as raw addresses",
                                    int(entry['offset_end']), entry['symbol'],
                                    sym_size)
                        except Exception:
                            pass
                    else:
                        # Convenience form: symbol with no
                        # offsets excludes the WHOLE function/object body,
                        # [addr, addr + st_size). A zero-size symbol cannot
                        # be excluded wholesale: refuse loudly, because a
                        # no-op exclusion silently un-protects the campaign.
                        _, sym_size, _ = c.elf_parser.get_object_symbol(
                            entry['symbol'])
                        if not sym_size:
                            raise ValueError(
                                f"symbol {entry['symbol']} has zero size in "
                                "the ELF; give explicit offset_start/"
                                "offset_end")
                        lo = base + int(entry.get('offset_start', 0))
                        hi = base + sym_size - 1
                else:
                    raise ValueError(f"unrecognized entry: {entry!r}")
            except Exception as e:
                raise CampaignSetupError(
                    f"injection_pc_exclude entry {entry!r} invalid: {e}")
            if hi < lo:
                raise CampaignSetupError(
                    f"injection_pc_exclude range reversed: {entry!r}")
            ranges.append((lo, hi))
        c._pc_exclusions_cache = ranges
        return ranges

    def describe_breakpoint_draw(self) -> dict:
        """What select_address() draws from, without drawing.

        Mirrors its precedence: a fixed inject_at_symbol / inject_at_addr,
        then the executed fim_breakpoint marker, then the golden hit
        histogram minus injection_pc_exclude, then a 2-byte aligned address
        of [fim_init, fim_exit]. The faultlist builder then draws the hit
        uniformly among the drawn PC's golden trips (hit 0 without any).
        Returns {strategy, count, how, uniform, support}: `count` is the
        number of (PC, hit) instants the draw is uniform over, None when the
        draw is not uniform over executed instructions; `support` the PCs or
        addresses it can return.
        """
        c = self._campaign
        plan = self._plan
        hits = getattr(c, 'window_hits', None) or {}

        def fixed(addr, what, strategy):
            # `how` is the draw's identity, so it names the resolved PC and
            # its hits only: inject_at_addr 0x104 and inject_at_symbol
            # kernel are the same draw when kernel is at 0x104. `source`
            # says how the config named it.
            trips = int(hits.get(addr, 0) or 0)
            if trips > 1:
                how = (f"breakpoint: the fixed PC 0x{addr:x}, then one of its "
                       f"{trips} golden hits uniformly")
            else:
                how = f"breakpoint: the fixed PC 0x{addr:x}, its first hit"
            return {"strategy": strategy, "count": max(trips, 1), "how": how,
                    "source": what, "uniform": True, "support": [addr]}

        def unknown(strategy, why):
            return {"strategy": strategy, "count": None, "how": f"breakpoint: {why}",
                    "uniform": False, "support": []}

        if not c.elf_parser:
            return unknown(None, "the ELF is not loaded, so the draw is not known")
        offset = plan.inject_at_offset
        if not isinstance(offset, int):
            offset = int(str(offset), 0)
        if plan.inject_at_symbol:
            try:
                addr = c.elf_parser.get_symbol_address(plan.inject_at_symbol) + offset
            except Exception:
                return unknown("fixed_pc", f"inject_at_symbol {plan.inject_at_symbol} "
                                           f"does not resolve")
            return fixed(addr, f"inject_at_symbol {plan.inject_at_symbol}+0x{offset:x}",
                         "fixed_pc")
        if plan.inject_at_addr is not None:
            addr = plan.inject_at_addr
            addr = (addr if isinstance(addr, int) else int(str(addr), 0)) + offset
            return fixed(addr, "inject_at_addr", "fixed_pc")
        try:
            marker = c.elf_parser.get_symbol_address('fim_breakpoint')
        except Exception:
            marker = None
        if marker is not None and marker in hits:
            return fixed(marker, "the executed fim_breakpoint marker", "marker")
        if hits:
            exclusions = self.pc_exclusions()
            kept = [pc for pc in hits if not any(lo <= pc <= hi for lo, hi in exclusions)]
            count = sum(int(hits[pc]) for pc in kept)
            how = (f"breakpoint: an executed instruction of the golden window uniformly "
                   f"({count} executions of {len(kept)} PCs): a PC weighted by its golden "
                   f"hit count, then one of its hits")
            if exclusions:
                gone = [pc for pc in hits if pc not in kept]
                how += (f"; injection_pc_exclude "
                        f"({', '.join(f'0x{lo:x}-0x{hi:x}' for lo, hi in exclusions)}) "
                        f"removed {len(gone)} PCs, {sum(int(hits[pc]) for pc in gone)} "
                        f"executions")
            return {"strategy": "histogram", "count": count or None, "how": how,
                    "uniform": bool(count), "support": kept}
        try:
            start = c.elf_parser.get_symbol_address('fim_init')
        except Exception:
            return unknown("aligned_address", "fim_init does not resolve")
        try:
            end = c.elf_parser.get_symbol_address('fim_exit')
        except Exception:
            try:
                text_start, text_size = c.elf_parser.get_section_info('.text')
                end = text_start + text_size
            except Exception:
                return unknown("aligned_address", "fim_exit and .text do not resolve")
        if end <= start:
            return unknown("aligned_address", "the window [fim_init, fim_exit] is empty")
        last = (end - start) // 2 * 2
        return {"strategy": "aligned_address", "count": None,
                "how": (f"breakpoint: no golden hit counts, so a 2-byte aligned address of "
                        f"[0x{start:x}, 0x{end:x}] is drawn and its first hit taken; an "
                        f"address that is not an executed instruction never fires, so the "
                        f"draw is not over executed instructions"),
                "uniform": False, "support": range(start, start + last + 1, 2)}

    def select_address(self) -> int:
        """
        Select random address within .text injection window for breakpoint mode.

        Uses fim_init symbol as window start and .text section end as window end.
        Picks 2-byte aligned address for RISC-V compressed instructions.

        Returns:
            Random address within injection window.

        Raises:
            CampaignExecutionError: If ELF parser unavailable or symbols not found.
        """
        c = self._campaign
        if not c.elf_parser:
            raise CampaignExecutionError(
                "ELF parser not initialized. Cannot resolve injection window addresses."
            )

        # An aligned random draw can still land inside a multi-byte instruction.
        # A fixed address or symbol pins every retry to a known breakpoint.
        inject_at_addr = self._plan.inject_at_addr
        inject_at_symbol = self._plan.inject_at_symbol
        # Optional byte offset added on top of the resolved symbol/addr. Lets a
        # config pin to a stable symbol (e.g. main, or a fim_inject_point marker)
        # plus a fixed displacement, so the target survives a recompile that
        # shifts absolute addresses but not the symbol's internal layout.
        inject_at_offset = self._plan.inject_at_offset
        if not isinstance(inject_at_offset, int):
            inject_at_offset = int(str(inject_at_offset), 0)
        if inject_at_symbol:
            try:
                addr = c.elf_parser.get_symbol_address(inject_at_symbol)
            except Exception as e:
                raise CampaignExecutionError(
                    f"Failed to resolve inject_at_symbol '{inject_at_symbol}': {e}"
                )
            addr += inject_at_offset
            self._logger.debug(
                f"Fixed injection address from symbol '{inject_at_symbol}'"
                f"+0x{inject_at_offset:x}: 0x{addr:x}"
            )
            return addr
        if inject_at_addr is not None:
            addr = inject_at_addr if isinstance(inject_at_addr, int) else int(str(inject_at_addr), 0)
            addr += inject_at_offset
            self._logger.debug(f"Fixed injection address from config: 0x{addr:x}")
            self.warn_explicit_pc_in_exclusion(addr, "inject_at_addr/symbol")
            return addr

        # Auto punctual marker: if the benchmark CALLED fim_breakpoint() in the
        # code-under-test, prefer it without needing inject_at_symbol in the
        # config. This is the right default for serial-feeder benchmarks, whose
        # UART spin-loop trip count dominates (and is not reproducible in) the
        # W4 histogram below -- a trip-count-weighted draw would land on the
        # spin instead of the control math. An explicit inject_at_symbol/addr
        # above still wins; absence of the marker falls through to W4.
        #
        # The marker is only used when its address ACTUALLY EXECUTED, i.e. it is
        # a key in the golden window_hits histogram. The SDK defines (and links)
        # fim_breakpoint into every benchmark even when uncalled (the build has
        # no --gc-sections), so resolving the symbol alone is not enough -- an
        # uncalled stub would wrongly pin every breakpoint-mode benchmark. An
        # uncalled stub never executes, so it is never a histogram key.
        try:
            marker_addr = c.elf_parser.get_symbol_address('fim_breakpoint')
            if marker_addr in c.window_hits:
                self.warn_explicit_pc_in_exclusion(marker_addr, "fim_breakpoint marker")
                self._logger.debug(
                    f"Fixed injection address from fim_breakpoint marker: "
                    f"0x{marker_addr:x} (golden trips={c.window_hits[marker_addr]})"
                )
                return marker_addr
        except Exception:
            pass

        # Preferred path (W4): draw the PC from the golden hit histogram. The
        # histogram keys are the instructions that ACTUALLY executed between the
        # fim_init() and fim_exit() CALL SITES in main -- i.e. the real
        # code-under-test (the loop body), not the fim_init marker stub. The
        # symbol-address range [symbol(fim_init), symbol(fim_exit)) is the body
        # of the fim_init stub function (the two markers are adjacent noinline
        # functions ~16 bytes apart), so drawing from it samples the stub, never
        # the loop -- and every stub PC trips once, collapsing K to 0. Drawing
        # from the histogram fixes both: a real in-loop PC AND a trip count > 1
        # that lets the hit-instance K spread. Weighted by trip count so the
        # draw is uniform over the program's actual in-window execution.
        if c.window_hits:
            pcs = list(c.window_hits.keys())
            # Optional PC exclusion. Spin-poll PCs (UART
            # busy-wait bodies) have wall-clock-dependent trip counts, so a
            # (PC, K) drawn on them is NOT deterministic and K can exceed the
            # injection run's actual trips (breakpoint never fires). Configs
            # list them under `injection_pc_exclude`; absent key = no change.
            exclusions = self.pc_exclusions()
            if exclusions:
                kept = [pc for pc in pcs
                        if not any(lo <= pc <= hi for lo, hi in exclusions)]
                dropped = len(pcs) - len(kept)
                if dropped and not getattr(c, '_pc_exclude_logged', False):
                    c._pc_exclude_logged = True
                    self._logger.info(
                        "injection_pc_exclude: dropped %d of %d histogram PCs "
                        "(%s)", dropped, len(pcs),
                        ", ".join(f"0x{lo:x}-0x{hi:x}" for lo, hi in exclusions))
                if not kept:
                    raise CampaignExecutionError(
                        "injection_pc_exclude removed every histogram PC; "
                        "check the exclusion ranges")
                pcs = kept
            weights = [c.window_hits[pc] for pc in pcs]
            address = self._prng.weighted_choice(pcs, weights)
            self._logger.debug(
                f"Selected injection address from window histogram: "
                f"0x{address:x} (golden trips={c.window_hits[address]})"
            )
            return address

        # Get window start from fim_init symbol
        try:
            window_start = c.elf_parser.get_symbol_address('fim_init')
            self._logger.debug(f"Injection window start (fim_init): 0x{window_start:x}")
        except Exception as e:
            raise CampaignExecutionError(
                f"Failed to resolve fim_init symbol: {e}. "
                "Ensure benchmark is instrumented with fim_init()."
            )

        # Get window end from fim_exit symbol. fim_init/fim_exit bracket the
        # code-under-test, so the random injection window is [fim_init, fim_exit].
        # Fall back to the .text section end (with a warning) only when the
        # benchmark is not instrumented with fim_exit.
        try:
            window_end = c.elf_parser.get_symbol_address('fim_exit')
            self._logger.debug(f"Injection window end (fim_exit): 0x{window_end:x}")
        except Exception:
            try:
                text_section = c.elf_parser.get_section_info('.text')
                text_start, text_size = text_section
                window_end = text_start + text_size
                self._logger.warning(
                    "fim_exit symbol not found; falling back to .text end "
                    f"(0x{window_end:x}) for injection window. Instrument the "
                    "benchmark with fim_exit() to bound the window to the "
                    "code-under-test."
                )
            except Exception as e:
                raise CampaignExecutionError(
                    f"Failed to resolve fim_exit symbol and .text section: {e}. "
                    "Cannot determine injection window bounds."
                )

        # Validate window
        if window_end <= window_start:
            raise CampaignExecutionError(
                f"Invalid injection window: end (0x{window_end:x}) <= start (0x{window_start:x})"
            )

        # Pick random 2-byte aligned address (RISC-V compressed instructions)
        # Generate random offset then align to 2-byte boundary
        max_offset = window_end - window_start
        random_offset = self._prng.randint(0, max_offset)
        aligned_offset = (random_offset // 2) * 2  # Align to 2 bytes
        address = window_start + aligned_offset

        self._logger.debug(
            f"Selected injection address: 0x{address:x} "
            f"(offset +{aligned_offset} from fim_init)"
        )

        return address
