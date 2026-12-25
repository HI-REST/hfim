# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Outcome classifier for fault injection results.

This module implements the FAIL* methodology for classifying fault injection
outcomes into five categories: MASKED, SDC, DETECTED, CRASH, and TIMEOUT.

Classification Priority (highest to lowest):
1. INFRASTRUCTURE_FAILURE: Fault was never written to hardware, or the run
   cannot be judged (the controller's marker)
2. CRASH: a crash_patterns string on the console
3. TIMEOUT: Execution exceeded time limit
4. CRASH: System crash, hang, or exception
5. DETECTED: Benchmark's own detection triggered
6. SDC: Silent Data Corruption (output differs, undetected)
7. MASKED: Fault had no observable effect

References:
- FAIL*: A Framework for Assessing the Fault Tolerance of Soft Error Mitigation Techniques
- Hari et al., "Relyzer: Exploiting application-level fault equivalence to analyze
  application resiliency to transient faults" (ASPLOS 2012)
"""

from enum import Enum
from typing import Any, Iterable, List, Optional, TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from fim.analysis.comparator import StateComparator
    from fim.analysis.observable_state import ObservableState


class Outcome(Enum):
    """
    Fault injection outcome categories following FAIL* methodology.

    Attributes:
        MASKED: Fault had no observable effect on output.
        SDC: Silent Data Corruption - wrong output, undetected by benchmark.
        DETECTED: Benchmark detected the fault (e.g., DMR mismatch).
        CRASH: System crash, exception, hang, or abnormal termination.
        TIMEOUT: Execution exceeded configured timeout limit.
        UNKNOWN: Classification failed or indeterminate.
    """
    MASKED = "masked"
    SDC = "sdc"
    DETECTED = "detected"
    CRASH = "crash"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"
    INFRASTRUCTURE_FAILURE = "infrastructure_failure"
    # NVMain endurance-driven stuck-at after N writes
    STUCK_AFTER_WEAR = "stuck_after_wear"
    # Cache ECC on read. A fault sat in the cache long enough
    # to be evicted without ever being read. Distinct from MASKED (which
    # means the workload computed correctly *despite* observing the
    # corrupted bits): a latent fault was never observed.
    #   LATENT_CLEAN  - line evicted clean; fault discarded with the line.
    #   LATENT_DIRTY  - line evicted dirty; corrupted bytes propagated to
    #                   L2 / DRAM with stale check bits (Liu et al. 2022
    #                   deferred writeback model).
    LATENT_CLEAN = "latent_clean"
    LATENT_DIRTY = "latent_dirty"
    # ECC check-bit injection. A fault in the SRAM cells
    # holding ECC check bits (not data bits) produces:
    #   - false-correct: decoder sees nonzero syndrome on a clean line,
    #     miscorrects a data bit, SDC results. The SECDED guarantee is
    #     ITSELF broken by this failure mode.
    #   - false-DUE: decoder signals 2-bit error on a clean line (no
    #     real data fault) - surfaces as DETECTED in our taxonomy.
    # ECC_FALSE_CORRECT is the dedicated bucket; false-DUE rolls into
    # DETECTED because the workload-side signature is identical.
    ECC_FALSE_CORRECT = "ecc_false_correct"
    # Tag-array parity injection outcomes. The tag SRAM
    # cell flipped; depending on whether the corrupted tag still
    # matches the lookup, the workload sees:
    #   TAG_FALSE_MISS  - would-have-hit becomes miss; extra L2/DRAM
    #                     fetch but the data the CPU reads is clean.
    #                     Workload-visible signature: slower.
    #   TAG_FALSE_HIT   - would-have-missed accidentally matches some
    #                     other resident block's tag; the CPU reads
    #                     bytes from the wrong line. Silent SDC; the
    #                     data ECC syndrome wouldn't catch it.
    #   TAG_LATENT      - corrupted tag never visited (line evicted
    #                     before the next lookup that would have
    #                     triggered the verdict).
    TAG_FALSE_MISS = "tag_false_miss"
    TAG_FALSE_HIT = "tag_false_hit"
    TAG_LATENT = "tag_latent"

    def __str__(self) -> str:
        """Return lowercase string representation."""
        return self.value



# ---------------------------------------------------------------------------
# Outcome vocabulary - the ONE place the outcome strings are enumerated.
# run_campaign, consolidate, reporter, ecc_quartet and burst_sdc derive
# every outcome list from the enum so a new outcome cannot silently drop
# out of a summary or a quartet filter.
# ---------------------------------------------------------------------------

# The classic five plus unknown, in the order summaries print them.
# INFRASTRUCTURE_FAILURE belongs here even though it describes the
# framework rather than the chip: a summary that lists six outcomes
# under "Total injections: 10" invites reading rates off a denominator
# that never ran. Counting it keeps the arithmetic honest; the outcome
# name says plainly that those runs measured nothing.
CORE_OUTCOME_ORDER = [
    Outcome.MASKED.value, Outcome.SDC.value, Outcome.DETECTED.value,
    Outcome.CRASH.value, Outcome.TIMEOUT.value, Outcome.UNKNOWN.value,
    Outcome.INFRASTRUCTURE_FAILURE.value,
]

# Report ordering: most severe first (reporter.py bar charts).
REPORT_OUTCOME_ORDER = [
    Outcome.SDC.value, Outcome.CRASH.value, Outcome.TIMEOUT.value,
    Outcome.DETECTED.value, Outcome.MASKED.value, Outcome.UNKNOWN.value,
]

# Outcomes that describe the simulated silicon (a fault was written and
# the run finished with a verdict). Excludes UNKNOWN and
# INFRASTRUCTURE_FAILURE, which describe the framework, not the chip.
NON_SILICON_OUTCOMES = frozenset({
    Outcome.UNKNOWN.value, Outcome.INFRASTRUCTURE_FAILURE.value,
})
SILICON_OUTCOMES = frozenset(
    o.value for o in Outcome if o.value not in NON_SILICON_OUTCOMES
)

# The outcomes only some targets produce (cache ECC, tags, NVMain wear).
EXTENDED_OUTCOMES = [o.value for o in Outcome if o.value not in CORE_OUTCOME_ORDER]

# Every outcome, for a summary that prints the ones that occurred: the
# classic five, the target-specific ones, then the framework rows. A summary
# that walks CORE_OUTCOME_ORDER alone loses rows its VALID count includes.
SUMMARY_OUTCOME_ORDER = [
    *(o for o in CORE_OUTCOME_ORDER if o not in NON_SILICON_OUTCOMES),
    *EXTENDED_OUTCOMES,
    *(o for o in CORE_OUTCOME_ORDER if o in NON_SILICON_OUTCOMES),
]

# Module-level set for fast "is this a valid outcome class?" checks
# Used by the outcome registration contract.
OUTCOME_CLASSES = frozenset(o.value for o in Outcome)


# Signatures of "simulator aborted mid-run" - to distinguish a genuine
# simulator crash (CRASH outcome) from a framework wiring gap
# (INFRASTRUCTURE_FAILURE outcome). Added to fix
# CLASSIFIER-CONSISTENCY-1: gem5 O3CPU's
#   `void gem5::o3::Commit::commitInsts(): Assertion ... failed`
# was being classified as INFRASTRUCTURE_FAILURE because state_dump.json
# never got written. It's a real simulator-level crash; should be
# reported as CRASH consistently with the wearstorm/NVMain
# "gem5 teardown noise" path which uses error_message tagging.
_SIMULATOR_ABORT_SIGNATURES = (
    "program aborted at tick",   # gem5 assertion / panic / fatal
    "panic:",                    # gem5 panic message prefix
    "fatal:",                    # gem5 fatal_if / fatal
    "Assertion `",               # generic C++ assertion (gem5, NVMain, etc.)
    "segmentation fault",        # SIGSEGV from a SimObject
    "--- BEGIN LIBC BACKTRACE ---",  # gem5's backtrace banner
    "QEMU: Terminated",          # qemu plugin path equivalent
)


# The ONE crash decision. Both simulator controllers fill
# InjectionRun.crashed through this function, and classify() consumes the
# flag plus the raw evidence, so the controllers, classify_batch and
# base_campaign share one rule and the evidence is never rewritten to make
# the classifier agree with the controller.

CRASH_SIGNATURES = (
    "panic", "abort", "fatal", "segfault", "segmentation fault",
    "page table fault",
)

INFRA_MARKERS = (
    "infrastructure failure",
    "failed to start qemu",
    "exited immediately",
    # Post-launch port theft: QEMU bound its port, then a second
    # process stole it before GDB connected. The fault was never
    # written, so this is infra, not a fault-induced crash.
    "failed to connect gdb",
)


def is_infrastructure_message(error_message: Optional[str]) -> bool:
    if not error_message:
        return False
    em = error_message.lower()
    return any(m in em for m in INFRA_MARKERS)


def fim_exit_is_crash(code: Optional[int]) -> bool:
    """Whether a verified fim_exit argument says the program crashed.

    fim_exit(0) is a normal end and fim_exit(1) the benchmark's own
    detection; any other value, a negative one included, is a crash. For a
    backend that read the guest's own argument (at the fim_exit breakpoint,
    or from the exit device), and only for it: a simulator's process status
    goes through decide_crash, whose rule 4 ignores it after a completed
    run. A negative argument reads the same way on QEMU (the exit device
    leaves a status above 1) and on full-system gem5. None: no code was
    read, so it says nothing.
    """
    return code is not None and code not in (0, 1)


def decide_crash(
    exit_code: Optional[int],
    completed: Optional[bool] = None,
    exit_cause: str = "",
    error_message: Optional[str] = None,
    timed_out: bool = False,
) -> bool:
    """Decide whether a run's evidence says the simulated program crashed.

    Rules, in order:
      1. A timeout is never a crash (TIMEOUT owns it).
      2. An abort signature in the exit cause or error message is a crash,
         whether or not the run "completed" (a post-injection panic still
         writes stats before gem5 aborts).
      3. A framework marker in the error message is never a crash (the
         fault was never written; INFRASTRUCTURE_FAILURE owns it).
      4. A completed run (stats + injection report present) is not a crash
         even with a non-zero exit code: gem5 v23 SE-mode segfaults in
         Py_FinalizeEx AFTER the run, on every run including golden.
      5. exit_code > 1 is a crash. exit_code == 1 is the benchmark's own
         DETECTED convention (fim_exit(1)), never a crash.
      6. A transport error with no exit status at all (gdb lost the
         target) is a crash.
    """
    if timed_out:
        return False
    text = f"{exit_cause or ''} {error_message or ''}".lower()
    if any(sig in text for sig in CRASH_SIGNATURES):
        return True
    if is_infrastructure_message(error_message):
        return False
    if completed:
        return False
    if exit_code is not None and exit_code > 1:
        return True
    if exit_code is None and error_message:
        return True
    return False


# Why a run that only the output comparison could judge was not judged: its
# output is not the guest's own stream (a gem5 SE console, a full-system
# script that never published the UART).
NO_GUEST_OUTPUT = (
    "infrastructure failure: the run has no guest output of its own to "
    "compare with the golden's (its package writes one, the run left none)")

# Why a run was not compared with a golden that records its guest output
# otherwise: one of them has the bytes of each guest stream, the other only
# text (a golden measured before the streams, MEASUREMENT_VERSION 4, or by
# another package). Their text is not the same output read the same way.
GOLDEN_STREAMS_MISMATCH = (
    "infrastructure failure: the run and the golden do not record the guest "
    "output alike (one has the bytes of each stream, the other only text); "
    "measure the golden again")


def _guest_texts(output: str, output_streams: Optional[Sequence[bytes]]) -> List[str]:
    """Where the guest's markers (detection_string, crash_patterns) are
    searched: each guest output stream on its own when the run has them, so
    a marker never spans the end of one stream and the start of the next
    (the joined text puts stdout before stderr, whatever order the program
    wrote them in); else the output text.

    Each stream is searched as written and with its line endings read as
    a text file reads them (CRLF and a lone CR as LF), the text core 1.18.3
    searched: a marker that ends in LF, such as a YAML literal block
    ("DMR MISMATCH\n"), still matches a UART line that ends in CRLF, and a
    CRLF marker matches as written. Only the comparison reads the bytes."""
    if output_streams is None:
        return [output] if output else []
    texts = []
    for stream in output_streams:
        text = stream.decode("utf-8", errors="replace")
        texts.append(text)
        lines = text.replace("\r\n", "\n").replace("\r", "\n")
        if lines != text:
            texts.append(lines)
    return texts


def looks_like_simulator_abort(output: str) -> bool:
    """Return True iff `output` contains a known simulator-abort
    signature. Used by classify() to disambiguate
    `observed_state is None` between "simulator crashed" (CRASH)
    and "framework wiring missing" (INFRASTRUCTURE_FAILURE).
    """
    if not output:
        return False
    lowered = output.lower()
    for sig in _SIMULATOR_ABORT_SIGNATURES:
        if sig.lower() in lowered:
            return True
    return False


def outcome_is_final(result: Any) -> bool:
    """Whether a row's outcome is settled for good: an injection the
    integrity check rejected (fim.core.injection_integrity), or any row
    already classified infrastructure_failure. Such a row measured no
    fault outcome, so no device evidence (a producer's verdict, an outcome
    override) may replace its outcome. Every writer of a device-evidence
    outcome asks this first."""
    from fim.core.injection_integrity import is_rejection
    return (bool(getattr(result, "injection_rejected", None))
            or is_rejection(getattr(result, "error_message", None))
            or getattr(result, "outcome", None) == Outcome.INFRASTRUCTURE_FAILURE.value)


def _never_on_final(hook):
    """An outcome override that leaves a final row (outcome_is_final)
    alone, wherever and whenever it is called."""
    import functools

    @functools.wraps(hook)
    def guarded(result: Any) -> None:
        if outcome_is_final(result):
            return
        hook(result)
    return guarded


def apply_outcome_overrides(result: Any) -> None:
    """Every outcome override, in order, on one classified row: the one
    way a campaign applies device evidence to an outcome. A final row
    (outcome_is_final) keeps its outcome."""
    if outcome_is_final(result):
        return
    # An NVMain endurance failure dominates: the cell died whatever the
    # program did.
    override_outcome_for_endurance(result)
    # Cache ECC verdict overrides masked when the decoder detected an
    # uncorrectable error or the line was evicted unread.
    override_outcome_for_cache_ecc(result)
    # Tag-array parity verdict.
    override_outcome_for_tag_parity(result)
    # A full-system cache flip still in the array at fim_exit.
    override_outcome_for_resident_cache_fault(result)


@_never_on_final
def override_outcome_for_endurance(result: Any) -> None:
    """Endurance hook - if NVMain reported an endurance failure for this
    injection, override the instruction-level outcome with STUCK_AFTER_WEAR.

    Endurance failure dominates because it represents a physical-medium
    failure mode that's orthogonal to whether the workload completed:
    the cell died regardless of what the program was doing.

    Pure function, idempotent. Operates on the InjectionResult-shaped object
    (anything with `.endurance_failed` and `.outcome` attributes).
    """
    if getattr(result, "endurance_failed", None) is True:
        result.outcome = Outcome.STUCK_AFTER_WEAR.value


@_never_on_final
def override_outcome_for_resident_cache_fault(result: Any) -> None:
    """A masked row whose cache flip is still in the array at the end of
    the run (gem5 full-system single-run images: the run stops at
    fim_exit) is a latent fault: latent_dirty when its line is dirty
    there (a writeback would carry it to memory), latent_clean when it
    is clean (an eviction drops it). The output was right, so the row is
    not an SDC: the SDC count and its denominator (every silicon outcome)
    are unchanged; only masked splits into masked + latent_*.

    cache_fault_resident / cache_fault_dirty come from
    gem5_producers.parse_resident_cache_fault. Pure function, idempotent.
    """
    if getattr(result, "cache_fault_resident", None) is not True:
        return
    if result.outcome != Outcome.MASKED.value:
        return
    result.outcome = (Outcome.LATENT_DIRTY.value
                      if getattr(result, "cache_fault_dirty", None) is True
                      else Outcome.LATENT_CLEAN.value)


@_never_on_final
def override_outcome_for_cache_ecc(result: Any) -> None:
    """Cache ECC hook - reclassify based on cache ECC shadow-map verdict.

    Override matrix:
      - cache_evicted_unread True + classifier said masked/sdc/etc
          -> LATENT_CLEAN or LATENT_DIRTY (depending on the dirty flag
             captured by the producer; producer sets outcome directly).
      - cache_ecc_detected True (a read the ECC could not correct,
        SECDED or parity, on data or check bits)
          -> DETECTED, whatever the program did next (processor would
             trap in silicon). A row without that flag counts as detected
             when the engaged decoder saw 2 bits.
      - cache_ecc_corrected True + classifier said sdc
          -> MASKED (decoder corrected the bit; SDC is impossible).
            We trust the C++ verdict over a UART/state-dump
            misclassification.
      - everything else: leave classifier verdict alone.

    The producer already sets `result.outcome` to latent_* / detected
    when applicable; this function reapplies the rules after
    classify_batch overwrites outcome from UART/state. Pure function,
    idempotent.
    """
    engaged = getattr(result, "cache_ecc_engaged", None)
    if engaged is None:
        return

    evicted_unread = getattr(result, "cache_evicted_unread", None) is True
    corrected = getattr(result, "cache_ecc_corrected", None) is True
    detected = getattr(result, "cache_ecc_detected", None)
    if detected is None:
        detected = engaged and getattr(result, "cache_ecc_detected_bits", None) == 2
    false_correct = getattr(result, "ecc_false_correct", None) is True

    if false_correct:
        # ECC check-bit fault miscorrected a clean data bit.
        # Override regardless of classifier verdict.
        result.outcome = Outcome.ECC_FALSE_CORRECT.value
        return

    if detected:
        result.outcome = Outcome.DETECTED.value
        return

    if evicted_unread:
        # Producer set outcome to latent_clean/latent_dirty. If
        # classify_batch overwrote it (masked / sdc / etc), recover
        # the dirty/clean distinction from the producer's snapshot
        # at result.cache_evicted_dirty. The two outcomes are
        # silicon-distinct: latent_dirty propagated stale bytes to
        # L2/DRAM, latent_clean was discarded with the line.
        # Confusing them silently downgrades real propagation events
        # to no-ops in the SDC accounting.
        if result.outcome not in (
            Outcome.LATENT_CLEAN.value, Outcome.LATENT_DIRTY.value
        ):
            cache_dirty = getattr(result, "cache_evicted_dirty", None)
            if cache_dirty is True:
                result.outcome = Outcome.LATENT_DIRTY.value
            else:
                result.outcome = Outcome.LATENT_CLEAN.value
        return

    if corrected and result.outcome == Outcome.SDC.value:
        # The classifier saw a UART/state mismatch and called SDC, but
        # the ECC decoder corrected the bit before it reached the CPU.
        # The mismatch must be from somewhere else (test bug); trust
        # ECC and call it masked. Log on the result.sdc_details so the
        # reviewer can spot the discrepancy.
        prev_details = getattr(result, "sdc_details", "") or ""
        result.sdc_details = (
            (prev_details + " | " if prev_details else "")
            + "[cache ECC corrected; classifier SDC overridden -> masked]"
        )
        result.outcome = Outcome.MASKED.value


@_never_on_final
def override_outcome_for_tag_parity(result: Any) -> None:
    """Tag parity hook - reclassify based on tag-array parity verdict.

    The producer sets `result.outcome` to tag_false_miss /
    tag_false_hit / tag_latent when FIM-TAG markers were emitted.
    `classify_batch` then overwrites outcome from UART/state. This
    function reapplies the tag verdict afterward.

    Override matrix:
      - tag_fault_engaged True + producer-set tag_* outcome
        -> preserve the tag_* outcome (classifier verdict wrong here
           because the workload-side signature for a tag fault is
           often invisible: false_miss looks like extra latency,
           false_hit looks like correct data from a wrong line).
      - tag_fault_engaged True + no producer-set tag_* outcome
        -> default to tag_latent (the inform marker fired but the
           workload exit beat it).
    """
    engaged = getattr(result, "tag_fault_engaged", None)
    if engaged is not True:
        return

    tag_outcomes = (
        Outcome.TAG_FALSE_MISS.value,
        Outcome.TAG_FALSE_HIT.value,
        Outcome.TAG_LATENT.value,
    )
    if result.outcome not in tag_outcomes:
        # classify_batch overwrote the producer's tag verdict.
        # Restore from the producer's snapshot when present - silently
        # collapsing tag_false_hit (silent SDC) into tag_latent (no-op)
        # would lose a real silicon-visible event in the SDC accounting.
        snapshot = getattr(result, "tag_verdict_snapshot", None)
        if snapshot in tag_outcomes:
            result.outcome = snapshot
        else:
            # Conservative fallback - the fault registered but no
            # producer-side verdict survived. tag_latent is the
            # silicon-faithful no-effect interpretation.
            result.outcome = Outcome.TAG_LATENT.value


class ClassifierError(Exception):
    """Base exception for classifier-related errors."""
    pass


def outcome_statistics(outcomes: Iterable[str]) -> dict:
    """The outcome distribution of a campaign, from its outcomes alone.

    OutcomeClassifier.get_statistics documents the dictionary. It stands
    apart from the classifier because the fleet's consolidate() has CSV rows
    and no golden reference to build a classifier from.
    """
    outcomes = list(outcomes)
    total = len(outcomes)
    if total == 0:
        return {
            'total': 0,
            'valid_total': 0,
            'masked': {'count': 0, 'percentage': 0.0},
            'sdc': {'count': 0, 'percentage': 0.0},
            'detected': {'count': 0, 'percentage': 0.0},
            'crash': {'count': 0, 'percentage': 0.0},
            'timeout': {'count': 0, 'percentage': 0.0},
            'unknown': {'count': 0, 'percentage': 0.0},
            'dmr_effectiveness': 0.0,
        }

    # Count outcomes
    counts = {outcome.value: 0 for outcome in Outcome}
    for outcome in outcomes:
        if outcome in counts:
            counts[outcome] += 1
        else:
            counts['unknown'] += 1

    # Calculate percentages. Framework rows (infrastructure_failure,
    # unknown) say nothing about the silicon, so the outcome rates are
    # over the valid rows only; the framework rows keep a share of the
    # full total so they stay visible.
    invalid = sum(counts[o] for o in NON_SILICON_OUTCOMES)
    valid_total = total - invalid
    stats = {'total': total, 'valid_total': valid_total}
    for outcome_value in counts:
        count = counts[outcome_value]
        base = total if outcome_value in NON_SILICON_OUTCOMES else valid_total
        percentage = (count / base) * 100.0 if base > 0 else 0.0
        stats[outcome_value] = {
            'count': count,
            'percentage': percentage
        }

    # Calculate DMR effectiveness
    # Effectiveness = DETECTED / (DETECTED + SDC + CRASH)
    # This metric measures how well detection mechanisms work
    detected = counts[Outcome.DETECTED.value]
    sdc = counts[Outcome.SDC.value]
    crash = counts[Outcome.CRASH.value]

    denominator = detected + sdc + crash
    if denominator > 0:
        dmr_effectiveness = (detected / denominator) * 100.0
    else:
        dmr_effectiveness = 0.0

    stats['dmr_effectiveness'] = dmr_effectiveness

    return stats


class OutcomeClassifier:
    """
    Classifies fault injection results into outcome categories.

    The classifier determines the outcome based on:
    - Execution status (timeout, crash, normal completion)
    - Output comparison with golden reference
    - Detection string presence in output

    Classification follows strict priority order to ensure consistency.

    Example:
        >>> classifier = OutcomeClassifier(
        ...     detection_string="MISMATCH",
        ...     golden_output="Expected result: 42"
        ... )
        >>> outcome = classifier.classify(
        ...     timed_out=False,
        ...     crashed=False,
        ...     output="Expected result: 42",
        ...     error_message=None
        ... )
        >>> print(outcome)
        masked
    """

    def __init__(
        self,
        detection_string: Optional[str] = None,
        golden_output: Optional[str] = None,
        enable_strict_mode: bool = False,
        state_comparator: Optional["StateComparator"] = None,
        crash_patterns: Optional[List[str]] = None,
        golden_streams: Optional[Sequence[bytes]] = None,
    ):
        """
        Initialize the outcome classifier.

        Args:
            detection_string: String that indicates benchmark detected a fault
                            (e.g., "MISMATCH", "ERROR DETECTED"). Case-sensitive.
            golden_output: Expected output from golden run for comparison.
            enable_strict_mode: If True, require exact byte-for-byte match.
                              If False (default), use normalized comparison
                              (strips whitespace, ignores trailing newlines).
            state_comparator: Optional StateComparator for variable-based SDC detection.
                            When provided, SDC/MASKED classification uses ObservableState
                            comparison instead of UART output comparison. This follows
                            FAIL* methodology and is immune to UART corruption.
            crash_patterns: Output strings that mean the guest crashed
                            (e.g. "ZEPHYR FATAL ERROR"). Checked before the
                            timeout: an OS that halts after a fatal error
                            then times out, but the crash is the cause.
            golden_streams: The bytes of each of the golden's guest output
                            streams, as written (a gem5 package's simout, or
                            the program's stdout and stderr). A run that has
                            its own streams is compared with these, stream by
                            stream, instead of the decoded text. Given only
                            with golden_output, the same golden's text.

        Raises:
            ClassifierError: If both detection_string and golden_output are None
                           and state_comparator is also None.
                           Or golden_streams without golden_output.
        """
        if detection_string is None and golden_output is None and state_comparator is None:
            raise ClassifierError(
                "At least one of detection_string, golden_output, or state_comparator must be provided"
            )

        self.detection_string = detection_string
        self.golden_output = golden_output
        if golden_streams is not None and golden_output is None:
            raise ClassifierError(
                "golden_streams are the bytes of the golden's guest output: pass the "
                "same golden's text (golden_output) with them")
        self.golden_streams = tuple(golden_streams) if golden_streams is not None else None
        self.last_refusal: Optional[str] = None
        self.enable_strict_mode = enable_strict_mode
        self.state_comparator = state_comparator
        self.crash_patterns = list(crash_patterns or [])

        # Store last observed state for debugging
        self._last_observed_state: Optional["ObservableState"] = None
        self._last_sdc_details: Optional[str] = None

    def classify(
        self,
        timed_out: bool,
        crashed: bool,
        output: str,
        error_message: Optional[str] = None,
        exit_code: Optional[int] = None,
        observed_state: Optional["ObservableState"] = None,
        completed: Optional[bool] = None,
        output_comparable: Optional[bool] = None,
        simulator_abort: Optional[bool] = None,
        output_streams: Optional[Sequence[bytes]] = None,
    ) -> Outcome:
        """
        Classify a fault injection outcome.

        output_comparable False: the run has no guest output of its own
        (InjectionRun.output_comparable), so nothing is compared with the
        golden's; a run that only that comparison could judge is not judged
        (INFRASTRUCTURE_FAILURE, the reason in last_refusal).

        simulator_abort: the backend's reading of its own console for a
        simulator abort (InjectionRun.simulator_abort); None: `output` is
        read for one.

        output_streams: the bytes of each guest output stream of the run
        (InjectionRun.output_streams). With the golden's (golden_streams)
        they are what is compared: each stream with its counterpart, byte for
        byte in strict mode, else without leading and trailing whitespace. A
        line ending or a byte that does not decode is a difference, and so is
        text that moves from one stream to the other.
        When only one of the run and the golden has streams (a golden measured
        before them), nothing is compared: INFRASTRUCTURE_FAILURE, the reason
        (GOLDEN_STREAMS_MISMATCH) in last_refusal.

        Classification follows strict priority order:
        1. TIMEOUT: timed_out flag is True
        2. CRASH: exit_code > 1 OR (crashed flag is True OR error_message present)
        3. DETECTED: exit_code == 1 OR detection_string found in output (in
           one of output_streams, each on its own, when the run has them)
        4. SDC vs MASKED: Determined by state comparison or output comparison
           - If state_comparator is configured AND observed_state provided:
             * MASKED: observed_state matches golden state (regardless of UART)
             * SDC: observed_state differs from golden state (regardless of UART)
           - Otherwise (UART-based mode):
             * MASKED: exit_code == 0 AND output matches golden_output
             * SDC: exit_code == 0 AND output differs from golden_output

        The exit_code from fim_exit() provides reliable classification:
        - exit_code == 0: Benchmark completed successfully (MASKED or SDC)
        - exit_code == 1: Benchmark detected an error (DETECTED)
        - exit_code > 1: Benchmark crashed or unexpected error (CRASH)

        Args:
            timed_out: True if execution exceeded timeout limit.
            crashed: True if execution crashed or terminated abnormally.
            output: UART output captured during execution.
            error_message: Error message if exception occurred (None if successful).
            exit_code: QEMU exit code from fim_exit() (0=pass, 1=detected, >1=crash).
            observed_state: Optional ObservableState captured at program end.
                          When provided with state_comparator, enables variable-based
                          SDC detection (FAIL* methodology).

        Returns:
            Outcome enum value indicating classification.

        Raises:
            ClassifierError: If classification cannot be determined.

        Example:
            >>> # UART-based classification
            >>> classifier = OutcomeClassifier(
            ...     detection_string="DMR MISMATCH",
            ...     golden_output="Result: 100"
            ... )
            >>> classifier.classify(False, False, "Result: 100", None, 0)
            <Outcome.MASKED: 'masked'>
            >>> classifier.classify(False, False, "Result: 99", None, 0)
            <Outcome.SDC: 'sdc'>
            >>>
            >>> # Variable-based classification (professional mode)
            >>> state_comp = StateComparator("golden/benchmark")
            >>> classifier = OutcomeClassifier(
            ...     detection_string="DMR MISMATCH",
            ...     state_comparator=state_comp
            ... )
            >>> observed = ObservableState.capture(gdb, elf, vars)
            >>> classifier.classify(False, False, "", None, 0, observed)
            <Outcome.MASKED: 'masked'>  # if state matches golden
        """
        # Per-call comparison state. Left over from the previous row, it made
        # a DETECTED/CRASH/TIMEOUT row (which returns before comparing) report
        # the previous row's state_match.
        self._last_sdc_details = None
        self._last_observed_state = None
        self.last_refusal = None

        # Before everything: an injection the integrity check rejected
        # (another instruction, another mask) measured a fault this row
        # does not document, so its timeout, crash or output say nothing
        # about this one (fim.core.injection_integrity).
        from fim.core.injection_integrity import is_rejection
        if is_rejection(error_message):
            return Outcome.INFRASTRUCTURE_FAILURE

        # Priority 0: INFRASTRUCTURE_FAILURE. The controller's evidence that
        # no fault was written (or that the run cannot be judged) outranks
        # everything the run printed: a guest crash report in a run without
        # a fault is not the fault's doing. A QEMU boot flake (process exits
        # immediately, empty stdout/stderr) is not a crash either. Match both
        # the explicit marker and the raw launch-failure signatures emitted
        # at the QEMU start sites.
        if is_infrastructure_message(error_message):
            return Outcome.INFRASTRUCTURE_FAILURE

        # Priority 1: the guest printed its own crash report. A halted OS
        # then runs into the timeout, so this comes before it.
        texts = _guest_texts(output, output_streams)
        if self.crash_patterns and any(
                p in t for t in texts for p in self.crash_patterns):
            return Outcome.CRASH

        # Priority 2: TIMEOUT
        if timed_out:
            return Outcome.TIMEOUT

        # Priority 3: CRASH
        # The controller's verdict (decide_crash) wins. The raw exit code
        # and error message only count when the run did NOT complete:
        # a completed gem5 run (stats + injection report) exits non-zero
        # on every run from the Py_FinalizeEx teardown segfault, and that
        # noise must not become a silicon crash. Evidence is never
        # rewritten upstream to get this effect.
        if crashed:
            return Outcome.CRASH
        if not completed:
            if exit_code is not None and exit_code > 1:
                return Outcome.CRASH
            if error_message:
                return Outcome.CRASH

        # Priority 3: DETECTED
        # Check exit_code == 1 (benchmark detected error) or detection string in output
        if exit_code == 1:
            return Outcome.DETECTED
        if self.detection_string and any(self.detection_string in t for t in texts):
            return Outcome.DETECTED

        # Priority 4 & 5: SDC vs MASKED
        # At this point, exit_code is 0 (success) or None (unknown)

        # ─────────────────────────────────────────────────────────────
        # AUTHORITY: when observable_outputs is configured
        # AND state_dump.json is harvested, the byte-level state_dump
        # is authoritative. UART is a fallback ONLY for QEMU
        # benchmarks that publish results via stdout. This rule is
        # gated by tests/test_classifier_authority.py.
        # state_dump wins. Variable-based comparison takes precedence
        # over UART-based.
        # If state_comparator is configured we MUST have observed_state - otherwise
        # the result is uninterpretable. Falling back to UART comparison silently
        # would produce false SDCs for benchmarks like fibonacci that publish
        # results via memory variables (empty golden UART vs. non-empty gem5
        # framework prints would always mismatch). Surface this as an
        # INFRASTRUCTURE_FAILURE so it's visible in the CSV instead of hiding
        # behind a meaningless SDC/MASKED verdict.
        if self.state_comparator is not None:
            if observed_state is None:
                # State capture didn't run. Two distinct reasons:
                #
                #   (a) gem5 actually crashed mid-run (assertion failed,
                #       panic, SIGABRT) - the framework is fine, the
                #       simulated system aborted. This is a CRASH and
                #       should be reported as such.
                #
                #   (b) State capture wiring is missing for a backend
                #       (e.g. QEMU on a memory-only benchmark with no
                #       observable_outputs path) - the framework is
                #       broken. This is an INFRASTRUCTURE_FAILURE.
                #
                # Pre-fix the classifier collapsed both cases to (b),
                # which hid genuine simulator crashes (e.g. gem5 O3CPU's
                # `Commit::commitInsts` assertion fires when register
                # injection violates the thread-context invariants) as
                # framework-bug noise. Disambiguate by sniffing `output`
                # for known gem5/simulator abort signatures.
                aborted = (simulator_abort if simulator_abort is not None
                           else looks_like_simulator_abort(output))
                if aborted:
                    return Outcome.CRASH
                return Outcome.INFRASTRUCTURE_FAILURE

            # Professional mode: Compare actual computation results (immune to UART corruption)
            try:
                match, differences = self.state_comparator.compare_state(observed_state)

                # Store for get_sdc_details()
                self._last_observed_state = observed_state

                if match:
                    # Computation result matches golden - fault had no effect
                    self._last_sdc_details = None
                    return Outcome.MASKED
                else:
                    # Computation result differs - Silent Data Corruption detected
                    self._last_sdc_details = self.state_comparator.get_sdc_details()
                    return Outcome.SDC

            except Exception as e:
                # State comparison itself raised against a real captured
                # state (e.g. a typed-vs-bytes representation mismatch).
                # Falling back to UART here is wrong: memory-published
                # benchmarks have an empty golden UART, so every such row
                # would compare equal and read as MASKED. The verdict is
                # unknowable, so it is a framework failure.
                from fim.utils.logger import get_logger
                logger = get_logger("fim.analysis.classifier")
                logger.error(f"State comparison failed: {e}")
                self._last_sdc_details = None
                return Outcome.INFRASTRUCTURE_FAILURE

        # UART-based comparison: only of the guest's own output stream.
        if output_comparable is False:
            self.last_refusal = NO_GUEST_OUTPUT
            return Outcome.INFRASTRUCTURE_FAILURE
        if self.golden_output is None:
            # Cannot distinguish SDC from MASKED without golden output or state
            # If we reached here, execution completed without timeout/crash/detection
            # Conservative classification: assume UNKNOWN
            return Outcome.UNKNOWN

        # Compare output with golden reference: the streams' bytes when the
        # run and the golden both have them, the text when neither has. A
        # golden that has no streams for a run that has them (or the other
        # way round) recorded another output, so it decides nothing.
        if (output_streams is None) != (self.golden_streams is None):
            self.last_refusal = GOLDEN_STREAMS_MISMATCH
            return Outcome.INFRASTRUCTURE_FAILURE
        if output_streams is not None:
            if self._streams_match(tuple(output_streams), self.golden_streams):
                return Outcome.MASKED
            return Outcome.SDC
        if self._outputs_match(output, self.golden_output):
            return Outcome.MASKED
        else:
            return Outcome.SDC

    def _streams_match(self, streams1: Sequence[bytes], streams2: Sequence[bytes]) -> bool:
        """Each stream equal to its counterpart: byte for byte in strict
        mode, else without leading and trailing ASCII whitespace."""
        if len(streams1) != len(streams2):
            return False
        if self.enable_strict_mode:
            return all(a == b for a, b in zip(streams1, streams2))
        return all(a.strip() == b.strip() for a, b in zip(streams1, streams2))

    def _outputs_match(self, output1: str, output2: str) -> bool:
        """
        Compare two outputs for equivalence.

        In strict mode: exact byte-for-byte comparison.
        In normal mode: normalized comparison (strip whitespace, ignore trailing newlines).

        Args:
            output1: First output string.
            output2: Second output string.

        Returns:
            True if outputs are considered equivalent.
        """
        if self.enable_strict_mode:
            return output1 == output2
        else:
            # Normalized comparison: strip leading/trailing whitespace
            # This handles common variations in output formatting
            normalized1 = output1.strip()
            normalized2 = output2.strip()
            return normalized1 == normalized2

    def classify_batch(
        self,
        results: list,
        golden_output: Optional[str] = None,
        golden_streams: Optional[Sequence[bytes]] = None,
    ) -> list:
        """
        Classify multiple injection results in batch.

        This is a convenience method for classifying many results at once.
        Updates the 'outcome' field of each result in place.

        Args:
            results: List of InjectionResult objects to classify.
            golden_output: Override golden output for this batch (optional).
                         If None, uses the classifier's initialized golden_output.
            golden_streams: The overriding golden's streams, a pair with
                         golden_output: an override replaces the golden's
                         text and its streams together (None: a golden of
                         text only), never one without the other.

        Returns:
            List of classified results (same objects, modified in place).

        Raises:
            ClassifierError: If classification fails for any result.

        Example:
            >>> classifier = OutcomeClassifier(golden_output="OK")
            >>> results = [result1, result2, result3]
            >>> classified = classifier.classify_batch(results)
            >>> all(r.outcome is not None for r in classified)
            True
        """
        # Use provided golden_output if given, otherwise use initialized value
        effective_golden = golden_output if golden_output is not None else self.golden_output

        # Temporarily update golden_output if override provided
        original_golden = self.golden_output
        original_streams = self.golden_streams
        if golden_output is not None:
            self.golden_output = golden_output
            self.golden_streams = tuple(golden_streams) if golden_streams is not None else None
        elif golden_streams is not None:
            raise ClassifierError(
                "golden_streams override needs its golden_output: pass them together")

        try:
            for result in results:
                # A harness exception row (_create_error_result: the run
                # never produced an injection record) carries only the
                # exception text. Deriving TIMEOUT/CRASH from that text
                # turns "GDB MI response timeout" into a silicon TIMEOUT
                # and a KeyError into a CRASH, so these rows are framework
                # failures and never reach classify().
                if getattr(result, 'target_type', None) == 'error':
                    result.outcome = Outcome.INFRASTRUCTURE_FAILURE.value
                    result.state_match = None
                    continue
                # A run whose report says another fault went in (another
                # instruction, another mask) measured a fault this row does
                # not document. Its timeout, crash or output describe that
                # other fault, so none of them is a verdict on this one
                # (fim.core.injection_integrity).
                if getattr(result, 'injection_rejected', None):
                    result.outcome = Outcome.INFRASTRUCTURE_FAILURE.value
                    result.state_match = None
                    continue

                # Determine execution status flags
                # Prefer timed_out attribute if available, fallback to error_message parsing
                timed_out = getattr(result, 'timed_out', False)
                if not timed_out and result.error_message:
                    timed_out = "timeout" in result.error_message.lower()

                # The controller's crash verdict (decide_crash)
                # rides on the result when the backend supplied one; the
                # error_message derivation remains for producers
                # that never filled it (QEMU direct path).
                crashed = getattr(result, 'crashed', None)
                if crashed is None:
                    crashed = bool(result.error_message and not timed_out)
                completed = getattr(result, 'completed', None)

                # Get exit_code if available
                exit_code = getattr(result, 'exit_code', None)

                # Get observed_state if available (for variable-based SDC detection)
                observed_state = getattr(result, 'observed_state', None)

                # Classify outcome
                outcome = self.classify(
                    timed_out=timed_out,
                    crashed=crashed,
                    output=result.uart_output,
                    error_message=result.error_message,
                    exit_code=exit_code,
                    observed_state=observed_state,
                    completed=completed,
                    output_comparable=getattr(result, 'output_comparable', None),
                    simulator_abort=getattr(result, 'simulator_abort', None),
                    output_streams=getattr(result, 'output_streams', None),
                )

                # Update result object
                result.outcome = outcome.value
                if self.last_refusal:
                    result.error_message = "; ".join(
                        m for m in (self.last_refusal, result.error_message) if m)

                # Set state_match if state comparison was performed
                # The classify() method stores the last comparison result
                if self.state_comparator is not None and observed_state is not None:
                    # State comparison was performed - set state_match based on outcome
                    # MASKED means state matched, SDC means state mismatched
                    # For other outcomes (TIMEOUT, CRASH, DETECTED), state_match indicates
                    # whether the corrupted state matched the golden state (which may differ from outcome)
                    if outcome == Outcome.MASKED:
                        result.state_match = True
                    elif outcome == Outcome.SDC:
                        result.state_match = False
                    else:
                        # For CRASH/TIMEOUT/DETECTED, check the last comparison result
                        # (state may have been captured but outcome is not SDC/MASKED)
                        # If we have _last_observed_state, that means comparison was attempted
                        if self._last_observed_state is not None:
                            # If no SDC details, state matched
                            result.state_match = (self._last_sdc_details is None)
                        else:
                            # State comparison was not performed (e.g., crash before state capture)
                            result.state_match = None
                else:
                    # State comparison not configured or state not captured
                    result.state_match = None

                # Capture SDC details if available
                if outcome == Outcome.SDC:
                    sdc_details = self.get_sdc_details()
                    if sdc_details:
                        result.sdc_details = sdc_details
        finally:
            # Restore original golden_output and its streams
            self.golden_output = original_golden
            self.golden_streams = original_streams

        return results

    def get_statistics(self, results: list) -> dict:
        """
        Calculate outcome distribution statistics from classified results.

        Args:
            results: List of InjectionResult objects with 'outcome' field set.

        Returns:
            Dictionary with outcome counts and percentages:
            {
                'total': int,
                'masked': {'count': int, 'percentage': float},
                'sdc': {'count': int, 'percentage': float},
                'detected': {'count': int, 'percentage': float},
                'crash': {'count': int, 'percentage': float},
                'timeout': {'count': int, 'percentage': float},
                'unknown': {'count': int, 'percentage': float},
                'dmr_effectiveness': float  # DETECTED / (DETECTED + SDC + CRASH)
            }

        Example:
            >>> stats = classifier.get_statistics(results)
            >>> print(f"Masked: {stats['masked']['percentage']:.1f}%")
            Masked: 45.2%
        """
        return outcome_statistics(
            result.outcome if hasattr(result, 'outcome') else 'unknown'
            for result in results)

    def get_sdc_details(self) -> Optional[str]:
        """
        Get detailed information about the last SDC detection.

        This returns the detailed difference information from the last
        classify() call that resulted in SDC outcome. Useful for reporting
        and debugging which specific variables or memory regions were corrupted.

        Returns:
            String describing the differences, or None if last outcome wasn't SDC
            or if UART-based comparison was used.

        Example:
            >>> classifier = OutcomeClassifier(state_comparator=state_comp)
            >>> outcome = classifier.classify(..., observed_state=state)
            >>> if outcome == Outcome.SDC:
            ...     details = classifier.get_sdc_details()
            ...     print(f"Corruption: {details}")
            Corruption: sorted_array[5]: expected 42, got 43
        """
        return self._last_sdc_details

    def get_comparison_mode(self) -> str:
        """
        Get the active comparison mode.

        Returns:
            String describing the comparison mode:
            - "variable-based" if state_comparator is configured
            - "uart-based" if only golden_output is configured
            - "detection-only" if only detection_string is configured

        Example:
            >>> classifier = OutcomeClassifier(state_comparator=state_comp)
            >>> classifier.get_comparison_mode()
            'variable-based'
        """
        if self.state_comparator is not None:
            return "variable-based"
        elif self.golden_output is not None:
            return "uart-based"
        else:
            return "detection-only"
