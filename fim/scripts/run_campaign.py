#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
Campaign Runner Script for FIM.

This script orchestrates fault injection campaigns:
1. Loads campaign configuration from YAML
2. Initializes the appropriate campaign type (register/memory)
3. Executes N fault injections with PRNG-selected parameters
4. Loads golden run reference data for comparison
5. Classifies outcomes using OutcomeClassifier
6. Saves results to CSV in results/<campaign_id>/ directory

The campaign runner ensures reproducibility through seeded PRNG and provides
progress updates during execution.
"""

import argparse
import csv
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

# Add FIM package to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fim.campaigns import RegisterCampaign, MemoryCampaign
from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, CampaignSetupError
from fim.campaigns.campaign_view import campaign_spec
from fim.analysis import OutcomeClassifier, GoldenComparator, StateComparator
from fim.analysis.classifier import SUMMARY_OUTCOME_ORDER
from fim.utils import get_logger, initialize_logging
from fim.core.configuration.run_context import RunContext
from fim.core.clock_view import injection_clock
from fim.core.classifier_view import classifier_spec, uses_gem5_state_dump
from fim.core.results_view import results_spec
from fim.core.simulator_controller import CampaignStopped
from fim.utils.config import load_config, ConfigError
from fim.utils.provenance import CampaignProvenance
from fim.analysis.consolidate import prune_empty_columns


# Constants
DEFAULT_OUTPUT_DIR = "results"



class CampaignRunnerError(Exception):
    """Exception raised during campaign runner execution."""
    pass


class CampaignRunner:
    # The campaign View, built from self.config.
    campaign_spec = BaseCampaign.campaign_spec
    fault_plan = BaseCampaign.fault_plan

    """
    Orchestrates fault injection campaign execution and result analysis.

    The campaign runner coordinates campaign execution, golden data loading,
    outcome classification, and result persistence to CSV format.
    """

    def __init__(self, config_path: str, options: Optional[Dict[str, Any]] = None):
        """
        Initialize campaign runner.

        Args:
            config_path: Path to campaign configuration YAML file.
            options: Command Options (`--workers N` is {"num_workers": N}).
                The runner and its campaign load the file with the same ones.

        Raises:
            FileNotFoundError: If config file doesn't exist.
            ConfigError: If config is invalid.
        """
        if not os.path.exists(config_path):
            raise FileNotFoundError(f"Config file not found: {config_path}")

        self.config_path = config_path
        self.options = dict(options or {})
        self.config = load_config(config_path, self.options)
        # Flags of this invocation and the Golden binding the campaign
        # reports back (Run Facts, never config keys).
        self.run_context = RunContext()
        self.logger = get_logger("fim.runner")

        self._start_run_state()

    def _start_run_state(self) -> None:
        """Give the runner the empty state of a run that has not started.

        Everything one run builds lives here: its campaign and rows, its
        output directory, its classification and provenance, and the
        marker that its files are final. run() calls this before anything
        else, so a reused runner never holds the previous run's state, and
        an interrupt before the new run has outputs (save_partial) finds
        nothing to write instead of the previous run's directory.
        run_single_index assigns its own campaign, output directory and
        provenance before it writes, and its classifier comes from
        _load_golden_data, so it does not need the reset.
        """
        self.campaign = None
        self.campaign_id = None
        self.output_dir = None
        self.comparator = None
        self.state_comparator = None
        self.classifier = None
        self.provenance = None
        self.injected_nothing = None
        self._sampling_population = None
        self._single_index_csv = None
        # The size of the result run() finalized (signed by provenance.json).
        self._results_finalized: Optional[int] = None

    def run(self, shared_campaign_id: Optional[str] = None) -> str:
        """
        Execute the fault injection campaign.

        Returns:
            Campaign ID string.

        Raises:
            CampaignRunnerError: If campaign execution or classification fails.
        """
        self._start_run_state()
        self.logger.info("=" * 80)
        self.logger.info("FIM CAMPAIGN RUNNER")
        self.logger.info("=" * 80)
        self.logger.info(f"Configuration: {self.config_path}")
        self.logger.info(f"Benchmark: {self.campaign_spec.benchmark}")
        self.logger.info(f"Seed: {self.campaign_spec.seed}")
        self.logger.info(f"Injections: {self.campaign_spec.num_injections}")
        self.logger.info(f"Fault model: {self.campaign_spec.fault_model}")
        self.logger.info("=" * 80)

        try:
            # Create campaign instance
            self.campaign = self._create_campaign()
            self._pass_run_flags()
            # A caller that already announced an id (the gateway's inline
            # path) needs the results under THAT id, or the client cannot
            # find them by the id it was given.
            if shared_campaign_id:
                self.campaign._shared_output_dir = results_spec(
                    self.config).campaign_dir(shared_campaign_id)
            self.campaign_id = self.campaign.campaign_id

            # Setup campaign to create output directory (setup is idempotent)
            self.campaign.setup()
            self.output_dir = self.campaign.output_dir
            self._adopt_golden_binding()

            self.logger.info(f"Campaign ID: {self.campaign_id}")
            self.logger.info(f"Output directory: {self.output_dir}")

            # Initialize provenance: fingerprints all inputs NOW
            self.logger.info("Collecting provenance fingerprints...")
            self.provenance = CampaignProvenance(
                campaign_id=self.campaign_id,
                config=self.config,
                config_path=self.config_path,
                elf_path=self.campaign.elf_path,
            )
            self._record_artifacts()

            # Load golden run data
            self.logger.info("Loading golden run reference data...")
            self._load_golden_data()

            # Build faultlist upfront (needed by both sequential and parallel
            # paths): a pre-generated faultlist_csv when set, else the seeded
            # PRNG. build_faultlist() is the single generate-or-load decision.
            self.campaign.faultlist = self.campaign.build_faultlist()
            self.campaign._save_faultlist(self.campaign.faultlist)

            # Statistical fault injection: the faultlist above is the cap,
            # drawn whole; the controller stops on a contiguous prefix.
            sampler = self._make_sampler()
            self.campaign._sampling_controller = sampler

            # campaign_start hook (failure
            # aborts before injection 1) + campaign coprocess spawn.
            _lc = getattr(self.campaign, 'lifecycle', None)
            if _lc is not None:
                from fim.core.lifecycle import LifecycleAbort as _LCAbort
                try:
                    _lc.campaign_begin(
                        self.campaign._lifecycle_campaign_values())
                except _LCAbort as e:
                    raise CampaignExecutionError(str(e))

            # --- Execution: sequential or parallel ---
            num_workers = self.campaign_spec.num_workers
            start_time = time.time()

            # The gem5 backend uses its own per-injection loop
            # (_run_gem5_campaign) which calls producers + classifier hook.
            # Skip the QEMU-specific loop below entirely.
            _sim = getattr(self.campaign, '_sim_controller', None)
            if (self.campaign_spec.backend != 'qemu'
                    and getattr(_sim, 'injection_loop', 'staged') == 'replay'):
                # phase OVP-register: a replay backend runs its own loop
                # (no gem5 staging, producers or prerun), chosen by the
                # controller's capability rather than its name.
                self.logger.info(
                    f"Starting {self.campaign_spec.backend} replay: "
                    f"{len(self.campaign.faultlist)} injections")
                results = self.campaign._run_replay_campaign()
            elif self.campaign_spec.backend != 'qemu':
                self.logger.info(
                    f"Starting gem5 sequential execution: {len(self.campaign.faultlist)} injections"
                )
                results = self.campaign._run_gem5_campaign()
            elif num_workers > 1:
                from fim.campaigns.parallel_runner import ParallelExecutor
                self.logger.info(
                    f"Starting parallel execution: {num_workers} workers, "
                    f"{len(self.campaign.faultlist)} injections"
                )
                # lifecycle v1 is sequential-only: strip loudly for the
                # parallel executor exactly like the fleet rule.
                from fim.core.hook_view import hook_spec
                if _lc is not None and hook_spec(self.config).stated:
                    from fim.core.lifecycle import strip_for_fleet
                    strip_for_fleet(self.config, self.logger)
                    self.campaign.run_context.lifecycle_off = True
                    self.campaign.lifecycle = None
                    _lc = None
                executor = ParallelExecutor(num_workers=num_workers)
                results = executor.run(self.campaign, self.campaign.faultlist,
                                       sampler=sampler)
            else:
                self.logger.info(
                    f"Starting sequential execution: {len(self.campaign.faultlist)} injections"
                )
                # The campaign holds the same list, so save_partial() on
                # Ctrl-C sees every injection finished so far (it reads
                # campaign.results, which this loop never filled).
                results = []
                self.campaign.results = results
                num_injections = len(self.campaign.faultlist)
                for fault_spec in self.campaign.faultlist:
                    injection_id = fault_spec.index + 1
                    if sampler is not None and sampler.stopped:
                        break
                    try:
                        result = self.campaign._run_single_injection_from_spec(fault_spec)
                        results.append(result)
                        if sampler is not None:
                            sampler.record(fault_spec.index, result)
                        if _lc is not None:
                            _lc.injection_completed(injection_id)
                        if injection_id % 10 == 0 or injection_id == num_injections:
                            self.logger.info(f"Progress: {injection_id}/{num_injections}")
                    except _LCAbort if _lc is not None else () as e:
                        self.logger.error("lifecycle abort: %s", e)
                        self.campaign._cleanup_injection()
                        for rest in self.campaign.faultlist:
                            rid = rest.index + 1
                            if rid >= injection_id:
                                results.append(self.campaign._create_error_result(
                                    rid, f"not run (campaign aborted: {e})",
                                    outcome='infrastructure_failure'))
                        break
                    except Exception as e:
                        if results_spec(self.config).continue_on_error:
                            self.logger.warning(f"Injection {injection_id} failed: {e}")
                            results.append(self.campaign._create_error_result(injection_id, str(e)))
                            self.campaign._cleanup_injection()
                            if sampler is not None:
                                sampler.record(fault_spec.index, results[-1])
                        else:
                            raise

            if sampler is not None:
                results = self._sampled_results(sampler, results)

            execution_time = time.time() - start_time

            self.logger.info(f"Campaign execution complete: {len(results)} injections")
            self.logger.info(f"Injection phase wall time: {execution_time:.2f}s")
            if results:
                self.logger.info(f"Wall time per injection: {execution_time/len(results):.3f}s")

            # Classify outcomes. A pre-classified infrastructure_failure
            # (hook failed, coprocess dead, not-run remainder) is kept by
            # _apply_classification itself, the step every caller shares.
            self.logger.info("Classifying injection outcomes...")
            self._classify_outcomes(results)

            # lifecycle: injection_end hook fires with the FINAL outcome
            if _lc is not None:
                for r in results:
                    if not _lc.run_injection_end_hook(r.injection_id, r.outcome):
                        r.outcome = 'infrastructure_failure'
                        r.error_message = ((r.error_message or '') +
                                           ' [hooks.injection_end failed]').strip()

            # Write state.json files for SDC outcomes (task-067)
            # state_match is now set by classifier, so we can write conditionally
            self.logger.info("Writing state.json files for SDC outcomes...")
            self._write_state_files(results)

            # NOTE: write_result_files() call removed in task-066.
            # Result data is captured in injections.csv. Per-injection result.json
            # files were write-only (never read) and redundant.

            # Save results
            self.logger.info("Saving results to CSV...")
            self._save_results(results)

            # Save TSV report (task-069)
            self.logger.info("Generating consolidated TSV report...")
            self._save_tsv_report(results)

            # Cleanup per-injection directories if configured (task-070)
            self._cleanup_injection_directories()

            # Finalize and save provenance manifest
            self.logger.info("Finalizing provenance manifest...")
            num_failed = sum(1 for r in results if r.outcome == 'error' or r.error_message)
            self.provenance.record_simulator(
                getattr(self.campaign, 'resolved_simulator', None))
            self.provenance.finalize(
                results_csv_path=os.path.join(self.output_dir, "injections.csv"),
                report_tsv_path=os.path.join(self.output_dir, "report.tsv"),
                faultlist_path=os.path.join(self.output_dir, "faultlist.json"),
                num_completed=len(results) - num_failed,
                num_failed=num_failed,
            )
            provenance_path = os.path.join(self.output_dir, "provenance.json")
            content_hash = self.provenance.save(provenance_path)
            # injections.csv and its summaries are final and provenance.json
            # signs them: an interrupt from here on (campaign_end, say) must
            # not rewrite them.
            self._results_finalized = len(results)
            self.logger.info(f"Provenance saved to: {provenance_path}")
            self.logger.info(f"Content hash (reproducibility key): {content_hash}")

            # results.txt after provenance.json, whose start and end times
            # are its Duration. provenance.json does not hash it.
            self.logger.info("Generating results summary...")
            self._save_results_txt(results)

            # Print summary statistics
            self._print_summary(results)
            # Every injection an infrastructure failure: nothing was
            # injected, and the run must not exit as if it were measured.
            self.injected_nothing = (
                results[0].error_message or "no message"
                if results and all(r.outcome == 'infrastructure_failure' for r in results)
                else None)

            # campaign_end hook runs HERE,
            # after injections.csv exists ({injections_csv} names it). A
            # failing campaign_end aborts the campaign result.
            # Never leak a warm QEMU past the campaign.
            try:
                self.campaign._final_warm_cleanup()
            except Exception:
                pass
            lc = getattr(self.campaign, 'lifecycle', None)
            if lc is not None:
                from fim.core.lifecycle import LifecycleAbort
                try:
                    lc.campaign_finish(
                        os.path.join(self.output_dir, "injections.csv"))
                except LifecycleAbort as e:
                    raise CampaignExecutionError(str(e))

            self.logger.info("=" * 80)
            self.logger.info(f"CAMPAIGN COMPLETE: {self.campaign_id}")
            self.logger.info(f"Results saved to: {self.output_dir}")
            self.logger.info("=" * 80)

            self._save_campaign_log()

            return self.campaign_id

        except CampaignStopped as e:
            # The backend can run no more injections: the ones that ran are
            # real measurements, kept as an interrupted campaign keeps them.
            self.logger.error(f"Campaign stopped: {e}")
            try:
                saved = self.save_partial()
                kept = (f"The {saved} injections that ran before are in "
                        f"{self.output_dir}/injections.csv" if saved else "No injection had run")
            except Exception as exc:  # a failed rescue must not hide the reason
                kept = f"The injections that ran before could not be saved: {exc}"
            raise CampaignRunnerError(f"Campaign stopped: {e}. {kept}.") from e
        except Exception as e:
            self.logger.error(f"Campaign runner failed: {e}", exc_info=True)
            raise CampaignRunnerError(f"Campaign execution failed: {e}")
        finally:
            if self.campaign is not None:
                self.campaign.teardown()

    def run_single_index(self, index: int,
                         shared_campaign_id: Optional[str] = None) -> str:
        """Run EXACTLY ONE injection -- the spec at `index` in the campaign's
        own faultlist -- and write a one-row injections.csv for it.

        This is the distributed-worker entrypoint. The whole point is
        faultlist fidelity: the spec comes from the SAME build_faultlist() the
        single-process run uses (run(), line ~126), so spec `index` here is
        byte-identical to index `index` there -- whether that faultlist was
        PRNG-drawn or loaded from faultlist_csv. A worker pulling injection i
        therefore produces exactly the row single-process row i would, and the
        union of N workers' rows -> the single-process injections.csv. The
        expander's per-injection fault fields are NOT consulted; the index is
        the only thing that matters.

        Output goes to <output_dir>/injections/<index>/injections.csv so the
        consolidator (fim/analysis/consolidate.py) can gather one row per index
        without the N workers racing on a single file. When shared_campaign_id
        is given, ALL N index jobs root their <output_dir> at
        <config.output_dir>/<shared_campaign_id> -- without it each worker
        mints its own timestamped campaign dir, scattering the per-index rows
        into N separate trees so the consolidator only ever sees its own one
        row (3 indices land in 3 dirs and the tally comes back 1/3).
        """
        # Lifecycle v1 is inline-sequential
        # only; under fleet dispatch the keys are LOUDLY ignored.
        from fim.core.lifecycle import strip_for_fleet
        lifecycle_off = strip_for_fleet(self.config, self.logger)
        self.logger.info("Single-injection run: index=%d", index)
        from fim.campaigns.sampling_view import sampling_rule
        if sampling_rule(self.config) is not None:
            self.logger.warning(
                "sampling: a single index runs entry %d of the cap's faultlist; no stop "
                "check applies to one injection", index)
        self.campaign = self._create_campaign()
        self._pass_run_flags()
        self.campaign.run_context.lifecycle_off = lifecycle_off
        # Pin a shared output root BEFORE setup() so _create_output_directory
        # uses it instead of the per-process timestamped campaign_id dir.
        if shared_campaign_id:
            self.campaign._shared_output_dir = results_spec(
                self.config).campaign_dir(shared_campaign_id)
        self.campaign_id = self.campaign.campaign_id
        self.campaign.setup()
        self.output_dir = self.campaign.output_dir
        self._adopt_golden_binding()
        self.provenance = CampaignProvenance(
            campaign_id=self.campaign_id,
            config=self.config,
            config_path=self.config_path,
            elf_path=self.campaign.elf_path,
        )
        self._record_artifacts()
        self._load_golden_data()

        # SAME faultlist the full run builds (PRNG or faultlist_csv) -- the
        # fidelity guarantee.
        self.campaign.faultlist = self.campaign.build_faultlist()
        n = len(self.campaign.faultlist)
        if index < 0 or index >= n:
            raise CampaignRunnerError(
                f"inject-index {index} out of range [0,{n}) for this campaign"
            )
        self._save_fleet_faultlist(shared_campaign_id)
        fault_spec = self.campaign.faultlist[index]
        injection_id = fault_spec.index + 1

        # The backend's own single-row runner: QEMU's, or a replay
        # backend's (RTL, OVP), whose every row starts from reset and is
        # checked as the whole loop checks it. The gem5 per-injection logic
        # is inlined in _run_gem5_campaign's loop, not a single-spec method,
        # so a gem5 index fails loud rather than call a phantom.
        _sim = getattr(self.campaign, '_sim_controller', None)
        if self.campaign_spec.backend == 'qemu':
            run_one = self.campaign._run_single_injection_from_spec
        elif getattr(_sim, 'injection_loop', 'staged') == 'replay':
            run_one = self.campaign._run_replay_single
        else:
            raise CampaignRunnerError(
                f"run_single_index runs QEMU and replay backends (rtl, ovp); "
                f"{self.campaign_spec.backend} per-injection extraction from "
                f"_run_gem5_campaign is not yet implemented"
            )
        try:
            results = [run_one(fault_spec)]
        except Exception as e:  # match the sequential loop's tolerance
            if results_spec(self.config).continue_on_error:
                self.logger.warning("Injection %d failed: %s", injection_id, e)
                results = [self.campaign._create_error_result(injection_id, str(e))]
                self.campaign._cleanup_injection()
            else:
                raise

        self._classify_outcomes(results)

        # Same state.json the sequential runner writes. The one-row CSV
        # keeps a short sdc_details; the full observed array lives here,
        # next to that CSV, and is compared with the golden
        # observable_state.json. A masked injection writes nothing.
        self._write_state_files(results)

        # Write the per-index roll-up into the SAME per-injection dir the file
        # writer uses (injections/<id:04d>/, id = index+1, 1-based) instead of a
        # second bare-int dir (injections/<index>/). Two numbering schemes -- the
        # file writer's 0001..N and this writer's 0..N-1 -- produced a confusing
        # double tree (0001/output.txt next to 0/injections.csv). The
        # consolidator globs injections/*/injections.csv, so the dir name does
        # not matter to it; one dir per injection does matter to the human
        # reading the result tree.
        injection_id = fault_spec.index + 1
        index_dir = os.path.join(
            self.output_dir, "injections", str(injection_id).zfill(4))
        os.makedirs(index_dir, exist_ok=True)
        csv_path = os.path.join(index_dir, "injections.csv")
        with open(csv_path, 'w', newline='') as fh:
            fieldnames = list(results[0].to_dict().keys())
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow(results[0].to_dict())
        self.logger.info("Single-injection row written: %s", csv_path)
        self._single_index_csv = csv_path

        # Per-index provenance, merged by consolidate() into the campaign's
        # provenance.json. Without it a fleet campaign could not be traced to
        # the ELF, config, golden or core that produced it. Best effort: a
        # provenance failure must not lose the injection row.
        try:
            failed = 1 if results[0].outcome == 'infrastructure_failure' else 0
            self.provenance.record_simulator(
                getattr(self.campaign, 'resolved_simulator', None))
            self.provenance.finalize(results_csv_path=csv_path,
                                     num_completed=1 - failed,
                                     num_failed=failed)
            self.provenance.save(os.path.join(index_dir, "provenance.json"))
        except Exception as e:
            self.logger.warning("per-index provenance not written: %s", e)
        return self.campaign_id

    def _pass_run_flags(self) -> None:
        """Flags given to this runner (--allow-stale, --golden-key) reach
        the campaign's RunContext."""
        self.campaign.run_context.allow_stale = self.run_context.allow_stale
        self.campaign.run_context.expected_golden_key = self.run_context.expected_golden_key

    def _adopt_golden_binding(self) -> None:
        """The campaign resolved its Golden (golden_gate); read the
        reference data from the same key directory."""
        if self._golden_binding() is None:
            return
        for name in ("golden_dir", "golden_key", "checkpoint_dir"):
            setattr(self.run_context, name, getattr(self.campaign.run_context, name))

    def _golden_binding(self):
        from fim.campaigns.golden_gate import GoldenBinding
        binding = getattr(self.campaign, "golden_binding", None)
        return binding if isinstance(binding, GoldenBinding) else None

    def _record_artifacts(self) -> None:
        binding = self._golden_binding()
        if binding is not None and self.provenance is not None:
            self.provenance.record_artifacts(binding.provenance())

    def _create_campaign(self):
        """
        Create appropriate campaign instance based on configuration.

        Returns:
            Campaign instance (RegisterCampaign or MemoryCampaign).

        Raises:
            CampaignRunnerError: If campaign type is unsupported.
        """
        target_types = self.campaign_spec.target_types

        # cache_level_sweep accepts target_types as a
        # multi-cache-level list (e.g. [cache_l1d, cache_l1i]). Any
        # OTHER multi-target list is still rejected.
        if len(target_types) > 1:
            cache_levels = {"cache_l1d", "cache_l1i", "cache_l2"}
            if not all(t in cache_levels for t in target_types):
                raise CampaignRunnerError(
                    "Currently only single target type campaigns supported, "
                    f"got: {target_types}"
                )
        elif len(target_types) != 1:
            raise CampaignRunnerError(
                f"Currently only single target type campaigns supported, "
                f"got: {target_types}"
            )

        target_type = target_types[0]

        # fault: flop (RTL only) draws state elements of the design, as a
        # register campaign does, from the RTL controller's own draw.
        # A cache campaign on RTL (cache_l1i, cache_l1d: words of the
        # design's cache arrays) is drawn by the RTL controller the same way.
        rtl_cache = (self.campaign_spec.backend == "rtl"
                     and target_type in ("cache_l1d", "cache_l1i"))
        if target_type in ("register", "flop") or rtl_cache:
            self.logger.info("Creating %s fault injection campaign", target_type)
            return RegisterCampaign(self.config_path, self.options)
        elif target_type == "memory":
            self.logger.info("Creating memory fault injection campaign")
            return MemoryCampaign(self.config_path, self.options)
        elif target_type == "csr":
            # CSR rows, replayed by the OVP backend.
            from fim.campaigns.csr_campaign import CsrCampaign
            self.logger.info("Creating CSR fault injection campaign")
            return CsrCampaign(self.config_path, self.options)
        elif target_type in ("cache_l1d", "cache_l1i", "cache_l2"):
            # Cache injection (gem5 only).
            # See fim/campaigns/cache_campaign.py for the stub. QEMU
            # rejection is enforced inside CacheCampaign.inject_fault().
            from fim.campaigns.cache_campaign import CacheCampaign
            self.logger.info("Creating cache fault injection campaign (level=%s)", target_type)
            return CacheCampaign(self.config_path, self.options)
        elif target_type in (
            # ECC check-bit (parity) injection. Routes
            # through the same cache campaign as data-bit injection;
            # fim_inject.py rewrites the target back to cache_<level>
            # and sets check_bit_fault=true at the C++ Param level.
            "ecc_parity_l1d", "ecc_parity_l1i", "ecc_parity_l2",
        ):
            from fim.campaigns.cache_campaign import CacheCampaign
            self.logger.info(
                "Creating ECC check-bit fault campaign (target=%s)",
                target_type,
            )
            return CacheCampaign(self.config_path, self.options)
        elif target_type in (
            # Ultra Injector tier-3 targets. The campaign
            # layer's responsibility is minimal (generate faultspecs,
            # trust _run_gem5_campaign to dispatch on fault_target);
            # CacheCampaign's shape covers all of these.
            # cache_tag_parity uses the same pattern.
            # ruby_* coherence targets piggyback on the same
            # pass-through pattern; the gem5 controller picks the Ruby
            # inject_config and the C++ FIMController dispatches on the
            # fault_type string.
            "cache_tag", "cache_tag_parity",
            "coherence", "branch_pred", "tlb",
            "phys_reg", "rename_map", "rob", "lsq",
            "dram",
            "ruby_mshr", "ruby_tbe",
            "ruby_directory", "ruby_message_buffer",
            # NVM-resident tag store (Ruby+NVMain).
            "nvm_tags",
        ):
            from fim.campaigns.cache_campaign import CacheCampaign
            self.logger.info(
                "Creating ultra-injector fault campaign (target=%s)", target_type)
            return CacheCampaign(self.config_path, self.options)
        else:
            raise CampaignRunnerError(f"Unknown target type: {target_type}")

    def _load_golden_data(self):
        """
        Load golden run reference data for comparison.

        Raises:
            CampaignRunnerError: If golden data not found.
        """
        benchmark = self.campaign_spec.benchmark
        golden_dir = results_spec(self.config).golden_dir_for(self.run_context.golden_dir)

        if not os.path.exists(golden_dir):
            raise CampaignRunnerError(
                f"Golden run data not found for benchmark '{benchmark}'. "
                f"Run golden execution first: ./fim/scripts/fim.sh golden {benchmark}"
            )

        try:
            # Create golden comparator
            self.comparator = GoldenComparator(golden_dir)
            self.logger.info(f"Loaded golden data from: {golden_dir}")

            # Get detection string from config (for DMR benchmarks)
            spec = classifier_spec(self.config)
            detection_string = spec.detection_string

            # Check if observable_outputs is configured (variable-based SDC detection)
            if spec.observes:
                try:
                    # Create StateComparator for variable-based comparison
                    # Per-variable tolerances apply under comparison:
                    # tolerance (the documented contract); exact mode ignores
                    # them.
                    tolerances = spec.tolerances()
                    self.state_comparator = StateComparator(
                        golden_dir, variable_tolerances=tolerances)
                    if uses_gem5_state_dump(self.config):
                        from fim.core.gem5_observable import require_complete, required_layout
                        require_complete(
                            self.state_comparator.get_golden_state(), spec.observable_outputs,
                            layout=required_layout(self.campaign.elf_path, spec.observable_outputs),
                        )
                    self.logger.info(
                        f"Loaded observable state: {self.state_comparator.get_variable_count()} variables, "
                        f"{self.state_comparator.get_memory_region_count()} memory regions"
                    )
                    self.logger.info("Using variable-based SDC detection")
                except Exception as e:
                    # No UART fallback: a benchmark that publishes its
                    # result through observables usually has an empty
                    # golden UART, so every completed run would read as
                    # MASKED. The golden has to be retaken.
                    raise CampaignRunnerError(
                        f"observable_outputs is configured but the golden "
                        f"observable state in {golden_dir} could not be "
                        f"loaded ({e}). Re-run the golden for '{benchmark}'."
                    )

            # Create outcome classifier
            # Use normalized mode by default (strict mode = False)
            enable_strict = spec.strict
            self.classifier = OutcomeClassifier(
                golden_output=self.comparator.get_golden_output(),
                golden_streams=self.comparator.get_golden_streams(),
                detection_string=detection_string,
                enable_strict_mode=enable_strict,
                state_comparator=self.state_comparator,
                crash_patterns=(list(spec.crash_patterns)
                                if spec.crash_patterns is not None else None),
            )

            if detection_string:
                self.logger.info(f"Detection string: '{detection_string}'")

            # Log comparison mode
            comparison_mode = self.classifier.get_comparison_mode()
            self.logger.info(f"Comparison mode: {comparison_mode}")

        except Exception as e:
            raise CampaignRunnerError(f"Failed to load golden data: {e}")

    def _classify_outcomes(self, results: List) -> None:
        """
        Classify outcomes for all injection results.

        Args:
            results: List of InjectionResult objects.
        """
        self._apply_classification(results)

        # Count classifications
        outcome_counts = {}
        for result in results:
            outcome = result.outcome or "unknown"
            outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1

        self.logger.info("Outcome classification complete:")
        for outcome, count in sorted(outcome_counts.items()):
            percentage = (count / len(results)) * 100
            self.logger.info(f"  {outcome.upper()}: {count} ({percentage:.1f}%)")

    def _apply_classification(self, results: List) -> None:
        """The classifier and the outcome overrides, with no logging: the
        one classification step of a campaign. run() calls it through
        _classify_outcomes, the sampled campaign's stop check once per
        injection (classify_copy), and the interrupted save on the rows
        that finished.

        infrastructure_failure set before classification is a fact about
        the run (a failed hook, a dead coprocess, a not-run remainder), not
        a verdict from the output: those rows keep it and their message."""
        settled = {id(r): r.error_message for r in results
                   if getattr(r, "outcome", None) == "infrastructure_failure"}
        # Use batch classification for efficiency
        self.classifier.classify_batch(results)

        # Endurance override. classify_batch resolves
        # outcome from UART / state_dump, but an NVMain endurance
        # failure dominates: the cell died regardless of what the
        # program was doing. Re-apply the hook AFTER classification so
        # STUCK_AFTER_WEAR survives. Pure function, idempotent.
        # The overrides re-apply device evidence after classification,
        # except on a final row (an infrastructure failure, a rejected
        # injection): apply_outcome_overrides is the one place they run.
        from fim.analysis.classifier import apply_outcome_overrides
        for r in results:
            apply_outcome_overrides(r)
        for r in results:
            if id(r) in settled:
                r.outcome = "infrastructure_failure"
                r.error_message = settled[id(r)]

    # -- statistical fault injection ----------------------------------------

    def _make_sampler(self):
        """The SamplingController of a campaign with `sampling:`, else None.
        Without the block nothing below runs and the campaign is unchanged."""
        from fim.campaigns.sampling_view import describe, sampling_rule
        rule = sampling_rule(self.config)
        if rule is None:
            return None
        from fim.analysis.sampling_report import campaign_population, stratum_sizes
        from fim.campaigns.sampling_runner import SamplingController, classify_copy
        population = campaign_population(self.campaign, self.config)
        self._sampling_population = population
        instants = population["instants"]
        if self.fault_plan.injection_mode == "breakpoint" and not instants["count"]:
            self.logger.warning("sampling: %s", instants["how"])
        from fim.analysis.sampling_report import zone_name
        zones = population.get("zones") or {}
        faultlist = self.campaign.faultlist
        zone_of = None
        sizes, finite = stratum_sizes(zones, self.fault_plan.sampling_with_replacement)
        if len(zones) > 1 and rule.strata == "by_size":
            if all(sizes.values()):
                names = list(zones)

                def zone_of(i, _fl=faultlist, _names=names):
                    return zone_name(_fl[i].target_name, _names)
            else:
                self.logger.warning(
                    "sampling: the size of a zone is not known (%s); the stop check "
                    "pools the zones", {k: v for k, v in sizes.items() if not v})
        self.logger.info(describe(rule))
        return SamplingController(
            rule, classify_copy(self._apply_classification), zone_of,
            sizes if zone_of else None, finite_population=finite)

    def _sampled_results(self, sampler, results: List) -> List:
        """Close the sampled campaign and keep the rows of its prefix
        0..k-1 only. Rows that ran past the stop index are discarded."""
        if not sampler.stopped:
            sampler.finish()
        k = sampler.stop_index
        kept = [r for r in results if r.injection_id - 1 < k]
        kept.sort(key=lambda r: r.injection_id)
        self.campaign.faultlist = self.campaign.faultlist[:k]
        d = sampler.decision
        self.logger.info("sampling: %s at %d of the cap %d (%d discarded past it)",
                         d.reason, k, sampler.rule.cap, sampler.discarded)
        return kept

    def _write_sampling(self, results: List, reason: Optional[str] = None) -> Optional[dict]:
        """sampling.json, and the block metadata.json carries: the rule, the
        stop index and reason, the population of every zone and each
        outcome's estimate with its interval."""
        sampler = getattr(getattr(self, "campaign", None), "_sampling_controller", None)
        if sampler is None:
            return None
        from fim.analysis.sampling_report import sampling_report, write_sampling_json
        if reason is not None and not sampler.stopped:
            sampler.finish(reason)
        population = getattr(self, "_sampling_population", None) or {}
        report = sampling_report(
            sampler.record_dict(), [r.outcome for r in results], population,
            [str(r.target_name) for r in results], self.config)
        from fim.analysis.sampling_report import campaign_identity
        prov = getattr(self, "provenance", None)
        report["identity"] = campaign_identity(
            getattr(prov, "_input_hashes", None) or {}, self.campaign_spec.fault_model,
            self.campaign_spec.backend, self.campaign_spec.multi_bit_count,
            population.get("instants") or {}, getattr(prov, "_artifacts", None) or {})
        write_sampling_json(self.output_dir, report)
        # faultlist.json lists what ran; the rest of the cap is the seed's.
        try:
            self.campaign._save_faultlist(self.campaign.faultlist)
        except Exception as e:  # the estimate is written; the list is a convenience
            self.logger.warning("sampling: faultlist.json not rewritten: %s", e)
        return report

    def _save_fleet_faultlist(self, shared_campaign_id: Optional[str]) -> None:
        """faultlist.json for a fleet campaign, which has no setup of its own
        to write it. Every index builds this same list, so the first one here
        writes it, under the id the shared directory carries (each process
        has an id of its own). Best effort: a missing faultlist.json must not
        lose the injection."""
        if os.path.exists(os.path.join(self.output_dir, "faultlist.json")):
            return
        try:
            self.campaign._save_faultlist(self.campaign.faultlist,
                                          campaign_id=shared_campaign_id)
        except CampaignSetupError as e:
            self.logger.warning("faultlist.json not written: %s", e)

    def _write_state_files(self, results: List) -> None:
        """
        Write state.json files for SDC outcomes (task-067).

        Following SOFIA's approach, state.json is only saved when the observable state
        differs from golden (SDC). For masked outcomes the state is identical to golden
        (no point saving), for timeout/crash the state wasn't captured.

        Args:
            results: List of InjectionResult objects with state_match set by classifier.
        """
        sdc_count = 0
        skipped_count = 0

        for result in results:
            # Only write state.json if state_match is False (SDC)
            if result.observed_state is not None and result.state_match is False:
                try:
                    self.campaign.injection_file_writer.write_state(
                        result.injection_id,
                        result.observed_state,
                        result.state_match
                    )
                    sdc_count += 1
                except Exception as e:
                    self.logger.warning(
                        f"Failed to write state.json for injection {result.injection_id}: {e}"
                    )
            else:
                # Skipped: state_match=True (masked), state_match=None (not captured), or observed_state=None
                skipped_count += 1

        total = len(results)
        self.logger.info(
            f"State files written: {sdc_count} SDC outcomes, "
            f"{skipped_count} skipped (masked/timeout/crash)"
        )
        if sdc_count > 0:
            savings_percent = (skipped_count / total) * 100
            self.logger.info(f"Disk savings: ~{savings_percent:.1f}% (only SDC outcomes get state dumps)")

    def _save_campaign_log(self) -> None:
        """Keep this campaign's own log beside its results.

        The file logger writes every campaign to one logs/fim.log, so
        reading back what a particular run did meant picking its lines
        out of a shared file. Nothing said the file existed, which is
        why people redirect the terminal instead and end up with the
        log somewhere the results are not.
        """
        try:
            from fim.utils.logger import default_log_dir
            src = default_log_dir() / "fim.log"
            if not src.is_file():
                return
            lines = [ln for ln in src.read_text(errors="replace").splitlines(True)
                     if self.campaign_id in ln]
            if not lines:
                return
            dest = Path(self.output_dir) / "campaign.log"
            dest.write_text("".join(lines))
            self.logger.info(f"Campaign log saved to: {dest}")
        except OSError:
            pass  # the results are the deliverable; the log is a convenience

    def save_partial(self) -> int:
        """Write whatever injections finished, and report how many.

        Called when a run is interrupted. Uses the same writers as a
        completed campaign, so a partial result is read exactly like a
        whole one; the row count is what says it is partial.
        """
        finalized = getattr(self, "_results_finalized", None)
        if finalized is not None:
            # run() already wrote the whole result and its provenance;
            # rewriting would break the signature it recorded.
            return finalized
        campaign = getattr(self, "campaign", None)
        results = list(getattr(campaign, "results", []) or [])
        if not results:
            return 0
        # An interrupt can land before the classifier is built, and the
        # rows are worth keeping either way: classify what can be
        # classified, then write.
        if getattr(self, "classifier", None) is None:
            # The writers below read statistics off the classifier, and an
            # interrupt can land before one is built. A bare classifier
            # counts outcomes that are already set without needing the
            # golden reference a full one carries.
            from fim.analysis.classifier import OutcomeClassifier
            try:
                self.classifier = OutcomeClassifier(golden_output="")
            except Exception:
                return 0
        try:
            # The classification a completed campaign gives the same rows:
            # the classifier and the outcome overrides, in one step.
            self._apply_classification(results)
        except Exception:
            pass  # outcomes already on the rows are what get written
        sampler = getattr(campaign, "_sampling_controller", None)
        if sampler is not None:
            # Only the contiguous prefix is a sample; an interrupted run is
            # not stopped by the rule and says so.
            from fim.analysis.sampling import contiguous_prefix
            k = contiguous_prefix({r.injection_id - 1: r for r in results})
            results = sorted((r for r in results if r.injection_id - 1 < k),
                             key=lambda r: r.injection_id)
            if not sampler.stopped:
                sampler.finish("interrupted")
        self._save_results(results)
        try:
            self._save_tsv_report(results)
        except Exception:
            pass  # the CSV is the result; the TSV is a convenience
        self._save_campaign_log()
        return len(results)

    def _save_results(self, results: List) -> None:
        """
        Save injection results to CSV file.

        Args:
            results: List of InjectionResult objects.

        Raises:
            CampaignRunnerError: If saving fails.
        """
        csv_path = os.path.join(self.output_dir, "injections.csv")

        try:
            with open(csv_path, 'w', newline='') as csvfile:
                # Get field names from first result
                if results:
                    rows = [r.to_dict() for r in results]
                    fieldnames = list(rows[0].keys())
                    # Drop the gem5 cache/power/ECC columns that are empty for
                    # this run (e.g. a QEMU register/memory campaign), keeping
                    # the human-facing CSV readable. Schema stays identical to
                    # the distributed path (both prune the same way).
                    fieldnames = prune_empty_columns(fieldnames, rows)
                else:
                    rows = []
                    # Empty results - use default fields
                    fieldnames = [
                        'injection_id', 'timestamp', 'instruction_count',
                        'target_type', 'target_name', 'original_value',
                        'faulty_value', 'bit_position', 'outcome',
                        'execution_time', 'error_message'
                    ]

                writer = csv.DictWriter(
                    csvfile, fieldnames=fieldnames, extrasaction='ignore')
                writer.writeheader()

                for row in rows:
                    writer.writerow(row)

            self.logger.info(f"Results saved to: {csv_path}")
            self.logger.info(f"Total rows: {len(results)}")

            # Also save campaign metadata
            self._save_metadata(results)

        except Exception as e:
            raise CampaignRunnerError(f"Failed to save results: {e}")

    def _save_metadata(self, results: List) -> None:
        """
        Save campaign metadata to JSON file.

        Args:
            results: List of InjectionResult objects.
        """
        metadata_path = os.path.join(self.output_dir, "metadata.json")

        # Calculate statistics
        stats = self.classifier.get_statistics(results)

        metadata = {
            'campaign_id': self.campaign_id,
            'config_path': self.config_path,
            'benchmark': self.campaign_spec.benchmark,
            'seed': self.campaign_spec.seed,
            'num_injections': self.campaign_spec.num_injections,
            'sampling_with_replacement': self.fault_plan.sampling_with_replacement,
            # Record the worker count so downstream tests can
            # distinguish workers=1 from workers=4 campaigns on disk (byte-identity check).
            'num_workers': self.campaign_spec.num_workers,
            # multi_bit_count consumes additional PRNG draws
            # via set-sampling (while-loop with collisions). Two campaigns
            # with the same seed but different multi_bit_count produce
            # DIFFERENT icount sequences after row 0. Surface in metadata
            # so a seed-stability check can pair only on identical PRNG
            # consumption shapes - without this field it would silently
            # pair campaigns that have no business being matched.
            'multi_bit_count': self.campaign_spec.multi_bit_count,
            'fault_model': self.campaign_spec.fault_model,
            'target_types': self.campaign_spec.target_types,
            'detection_string': self.campaign_spec.detection_string,
            'statistics': stats,
            'completed_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }

        target = self._build_target_block(results)
        if target is not None:
            metadata['target'] = target

        sampling = self._write_sampling(results)
        if sampling is not None:
            metadata['sampling'] = sampling

        rescaled = self._rescaled(stats)
        if rescaled is not None:
            metadata['statistics_rescaled'] = rescaled

        with open(metadata_path, 'w') as f:
            json.dump(metadata, f, indent=2)

        self.logger.debug(f"Metadata saved to: {metadata_path}")

    def _rescaled(self, stats: dict) -> Optional[Dict[str, Any]]:
        """An RTL draw that pruned targets: each rate over the bits drawn
        from and over every chosen bit (rtl_report.rescaled_rates); None
        for any other campaign, whose outputs then do not change."""
        if self.campaign_spec.backend != 'rtl' or not self.output_dir:
            return None
        from fim.analysis.rtl_report import counts_of, rescaled_rates
        try:
            return rescaled_rates(self.output_dir, counts_of(stats))
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _build_target_block(self, results: List) -> Optional[Dict[str, Any]]:
        """Record what was actually injected: the resolved address range and its
        byte extent. Only memory campaigns resolve a range; register campaigns
        have no span to report. The range is read off the campaign after setup(),
        so it reflects what the resolver actually picked (section header, linker
        symbols, symbol-table st_size, or an explicit range).

        Exception: breakpoint .stack-live. There _memory_start/_memory_end hold
        the FULL 16 KB reservation as a placeholder (the real lower bound is the
        live SP, re-read per injection and never written back to the campaign).
        Recording the placeholder would claim 16 KB for a ~140 B live frame. So
        for that one mode we derive the OBSERVED live span from the injected
        addresses in the result rows instead, and flag span_source='observed'."""
        if not isinstance(self.campaign, MemoryCampaign):
            return None

        start = getattr(self.campaign, '_memory_start', None)
        end = getattr(self.campaign, '_memory_end', None)
        if start is None or end is None:
            return None

        if self.campaign_spec.target_variable:
            mode, name = 'variable', self.campaign_spec.target_variable
        elif self.campaign_spec.section:
            mode, name = 'section', self.campaign_spec.section
        else:
            mode, name = 'range', None

        block = {
            'mode': mode,
            'name': name,
            'start': f"0x{start:x}",
            'end': f"0x{end:x}",
            'bytes': end - start,
            'access_size': getattr(self.campaign, '_memory_access_size', None),
        }

        # breakpoint .stack-live: replace the placeholder reservation with the
        # observed live span (min/max actually-injected address from the rows).
        section = self.campaign_spec.section
        if (section in ('.stack-live', 'stack-live')
                and injection_clock(self.config).injection_mode == 'breakpoint'):
            observed = self._observed_address_span(results)
            stack_top = getattr(self.campaign, '_stack_top', None)
            block['span_source'] = 'observed'
            if stack_top is not None:
                block['stack_top'] = f"0x{stack_top:x}"
            if observed is not None:
                lo, hi = observed
                block['start'] = f"0x{lo:x}"
                block['end'] = f"0x{hi:x}"
                block['bytes'] = hi - lo
            else:
                # No memory rows landed (all errored) -- don't claim a span.
                block['start'] = None
                block['end'] = None
                block['bytes'] = None

        return block

    @staticmethod
    def _observed_address_span(results: List) -> Optional[Tuple[int, int]]:
        """Min injected address and max (address + access_size proxy) across the
        memory result rows. target_name carries the address string for memory
        targets; rows that errored before resolving an address are skipped."""
        addrs = []
        for r in results:
            if getattr(r, 'target_type', None) != 'memory':
                continue
            name = getattr(r, 'target_name', None)
            if not name:
                continue
            try:
                addrs.append(int(str(name), 0))
            except (TypeError, ValueError):
                continue
        if not addrs:
            return None
        return min(addrs), max(addrs)

    def _save_tsv_report(self, results: List) -> None:
        """
        Save consolidated TSV report with one line per injection (task-069).

        Following SOFIA's approach, this generates a greppable tab-separated report
        with all injection data in a single file. This complements the CSV output
        with a human-friendly format optimized for command-line analysis (grep, awk, sort).

        Args:
            results: List of InjectionResult objects.

        Raises:
            CampaignRunnerError: If saving fails.
        """
        tsv_path = os.path.join(self.output_dir, "report.tsv")

        try:
            with open(tsv_path, 'w') as f:
                # Write header line
                header_fields = [
                    'index',
                    'target_type',
                    'target_name',
                    'instruction_count',
                    'bit_position',
                    'original_value',
                    'faulty_value',
                    'outcome',
                    'exit_code',
                    'execution_time',
                    'timed_out',
                    'state_match',
                    'error_message'
                ]
                # A multicore campaign also says which hart each fault hit.
                # Appended, and only then, so a single-core report keeps its
                # columns where scripts counting them expect.
                multicore = self.campaign_spec.num_cores > 1
                if multicore:
                    header_fields += ['target_core', 'target_cluster', 'target_pc']
                # Breakpoint mode on several harts: the hart whose arrival
                # was the stop and the harts at the point, after those.
                from fim.campaigns.arrivals import reports_arrivals
                arrivals = (multicore and self.fault_plan.injection_mode == "breakpoint"
                            and reports_arrivals(self.config))
                if arrivals:
                    header_fields += ['arrival_core', 'harts_at_pc']
                f.write('\t'.join(header_fields) + '\n')

                # Write one line per injection
                for result in results:
                    # Extract register index for register targets (e.g., "x10" -> 10)
                    register_index = ''
                    if result.target_type == 'register' and result.target_name.startswith('x'):
                        try:
                            register_index = result.target_name[1:]  # Remove 'x' prefix
                        except (IndexError, ValueError):
                            register_index = ''

                    # Format state_match for TSV output
                    state_match_str = ''
                    if result.state_match is True:
                        state_match_str = 'True'
                    elif result.state_match is False:
                        state_match_str = 'False'
                    # else: None -> empty string

                    # Format fields
                    fields = [
                        str(result.injection_id),
                        result.target_type,
                        result.target_name,
                        str(result.instruction_count),
                        str(result.bit_position),
                        f"0x{result.original_value:x}",
                        f"0x{result.faulty_value:x}",
                        result.outcome or 'unknown',
                        str(result.exit_code) if result.exit_code is not None else '',
                        f"{result.execution_time:.3f}",
                        str(result.timed_out).lower(),  # true/false in lowercase for consistency
                        state_match_str,
                        (result.error_message or '').replace('\t', ' ').replace('\n', ' ')  # Sanitize error messages
                    ]
                    if multicore:
                        pc = getattr(result, 'target_pc', None)
                        fields += [
                            '' if getattr(result, 'target_core', None) is None else str(result.target_core),
                            '' if getattr(result, 'target_cluster', None) is None else str(result.target_cluster),
                            f"0x{pc:x}" if isinstance(pc, int) else (pc or ''),
                        ]
                    if arrivals:
                        core = getattr(result, 'arrival_core', None)
                        fields += ['' if core is None else str(core),
                                   getattr(result, 'harts_at_pc', None) or '']

                    f.write('\t'.join(fields) + '\n')

                # Write footer with summary statistics
                f.write('\n')  # Blank line before footer
                f.write('# CAMPAIGN SUMMARY\n')
                f.write('# ' + '=' * 78 + '\n')

                stats = self.classifier.get_statistics(results)
                f.write(f"# Campaign ID:\t{self.campaign_id}\n")
                f.write(f"# Benchmark:\t{self.campaign_spec.benchmark}\n")
                f.write(f"# Seed:\t{self.campaign_spec.seed}\n")
                f.write(f"# Fault Model:\t{self.campaign_spec.fault_model}\n")
                f.write(f"# Total Injections:\t{stats['total']}\n")
                f.write(f"# Valid Injections:\t{stats.get('valid_total', stats['total'])}\n")
                f.write('#\n')

                # Outcome distribution
                f.write('# Outcome Distribution:\n')
                for outcome_name in SUMMARY_OUTCOME_ORDER:
                    if outcome_name in stats:
                        outcome_data = stats[outcome_name]
                        count = outcome_data['count']
                        percentage = outcome_data['percentage']
                        if count > 0:  # Only show outcomes that occurred
                            f.write(f"#   {outcome_name.upper():12s}:\t{count:5d}\t({percentage:5.1f}%)\n")
                rescaled = self._rescaled(stats)
                if rescaled is not None:
                    from fim.analysis.rtl_report import summary_lines
                    f.write('#\n')
                    for line in summary_lines(rescaled):
                        f.write(f"# {line}\n")

                # DMR effectiveness (if applicable)
                if 'dmr_effectiveness' in stats and stats['dmr_effectiveness'] > 0:
                    effectiveness = stats['dmr_effectiveness']
                    f.write('#\n')
                    f.write(f"# DMR Effectiveness:\t{effectiveness:.1f}%\n")
                    f.write('#   (DETECTED / (DETECTED + SDC + CRASH))\n')

                f.write('# ' + '=' * 78 + '\n')

            self.logger.info(f"TSV report saved to: {tsv_path}")
            self.logger.info(f"Total rows: {len(results)}")

        except Exception as e:
            raise CampaignRunnerError(f"Failed to save TSV report: {e}")

    def _cleanup_injection_directories(self) -> None:
        """
        Remove per-injection directories after campaign completion.

        This cleanup step removes the injections/ directory containing per-injection
        debug files (registers.json, output.txt, state.json) after results are saved
        to CSV/TSV. This prevents gigabytes of debug files from accumulating in
        large campaigns (1300+ injections).

        The cleanup is controlled by the config option results.cleanup_injections
        (default: false). When enabled, only the consolidated reports (injections.csv,
        report.tsv, metadata.json, faultlist.json) are retained.

        SOFIA-style approach: compare in-process, persist only summary data.

        Raises:
            CampaignRunnerError: If cleanup fails.
        """
        # Check if cleanup is enabled (default: false)
        cleanup_enabled = results_spec(self.config).cleanup_injections

        if not cleanup_enabled:
            self.logger.debug("Injection directory cleanup disabled (results.cleanup_injections: false)")
            return

        injections_dir = os.path.join(self.output_dir, "injections")

        # Check if injections directory exists
        if not os.path.exists(injections_dir):
            self.logger.debug(f"Injections directory does not exist: {injections_dir}")
            return

        try:
            # Calculate size before cleanup for reporting
            import shutil

            dir_size_bytes = 0
            for dirpath, dirnames, filenames in os.walk(injections_dir):
                for filename in filenames:
                    filepath = os.path.join(dirpath, filename)
                    try:
                        dir_size_bytes += os.path.getsize(filepath)
                    except (OSError, FileNotFoundError):
                        # File may have been deleted or inaccessible
                        pass

            # Remove the entire injections/ directory tree
            shutil.rmtree(injections_dir)

            # Convert bytes to human-readable format
            if dir_size_bytes < 1024:
                size_str = f"{dir_size_bytes}B"
            elif dir_size_bytes < 1024 * 1024:
                size_str = f"{dir_size_bytes / 1024:.1f}KB"
            elif dir_size_bytes < 1024 * 1024 * 1024:
                size_str = f"{dir_size_bytes / (1024 * 1024):.1f}MB"
            else:
                size_str = f"{dir_size_bytes / (1024 * 1024 * 1024):.2f}GB"

            self.logger.info(f"Cleaned up injections/ directory: freed {size_str} of disk space")
            self.logger.debug(f"Removed directory: {injections_dir}")

        except Exception as e:
            raise CampaignRunnerError(f"Failed to cleanup injection directories: {e}")

    def _print_summary(self, results: List) -> None:
        """
        Print campaign summary statistics.

        Args:
            results: List of InjectionResult objects.
        """
        stats = self.classifier.get_statistics(results)

        self.logger.info("")
        self.logger.info("=" * 80)
        self.logger.info("CAMPAIGN SUMMARY")
        self.logger.info("=" * 80)
        self.logger.info(f"Total injections: {stats['total']}")
        self.logger.info("")
        self.logger.info("Outcome distribution:")

        # Print outcome categories
        for outcome_name in SUMMARY_OUTCOME_ORDER:
            if outcome_name in stats:
                outcome_data = stats[outcome_name]
                count = outcome_data['count']
                percentage = outcome_data['percentage']
                if count > 0:  # Only show outcomes that occurred
                    self.logger.info(
                        f"  {outcome_name.upper():12s}: {count:5d} ({percentage:5.1f}%)"
                    )
        rescaled = self._rescaled(stats)
        if rescaled is not None:
            from fim.analysis.rtl_report import summary_lines
            self.logger.info("")
            for line in summary_lines(rescaled):
                self.logger.info(line)

        self.logger.info("")

        # DMR effectiveness (if detection string configured)
        if 'dmr_effectiveness' in stats and stats['dmr_effectiveness'] > 0:
            effectiveness = stats['dmr_effectiveness']
            self.logger.info(f"DMR Effectiveness: {effectiveness:.1f}%")
            self.logger.info(
                "  (DETECTED / (DETECTED + SDC + CRASH))"
            )
            self.logger.info("")

    def _save_results_txt(self, results: List) -> None:
        """Generate a human-readable results.txt with table, stats, and provenance."""
        from fim.analysis.results_txt import write_results_txt
        campaign = getattr(self, "campaign", None)
        ran = getattr(campaign, "resolved_simulator", None)
        elf_path = getattr(campaign, "elf_path", None)
        txt_path = write_results_txt(self.output_dir, self.campaign_id, self.config, results,
                                     self.classifier.get_statistics(results), ran,
                                     elf_path=elf_path if isinstance(elf_path, str) else None)
        sampling_path = os.path.join(self.output_dir, "sampling.json")
        if getattr(getattr(self, "campaign", None), "_sampling_controller", None) is not None \
                and os.path.isfile(sampling_path):
            from fim.analysis.sampling_report import format_text
            with open(sampling_path) as f:
                section = format_text(json.load(f))
            with open(txt_path, "a") as f:
                f.write(section)
        self.logger.info(f"Results summary saved to: {txt_path}")


def main():
    """Main entry point for campaign runner."""
    parser = argparse.ArgumentParser(
        description="FIM Campaign Runner - Execute fault injection campaigns",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run campaign with default config
  %(prog)s fim/configs/quicksort_dmr.yaml

  # Run with custom log level
  %(prog)s fim/configs/quicksort_dmr.yaml --log-level DEBUG

  # Run campaign and display verbose output
  %(prog)s fim/configs/quicksort_dmr.yaml -v
        """
    )

    parser.add_argument(
        'config',
        help='Path to campaign configuration YAML file'
    )

    parser.add_argument(
        '--log-level',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        default=None,
        help="Logging level (default: the config's log_level, else INFO)"
    )

    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Verbose output (equivalent to --log-level DEBUG)'
    )

    parser.add_argument(
        '--log-file',
        help='Log file path (default: logs/fim.log)'
    )

    parser.add_argument(
        '--workers',
        type=int,
        default=None,
        metavar='N',
        help='Number of parallel workers (overrides config num_workers)'
    )

    parser.add_argument(
        '--inject-index',
        type=int,
        default=None,
        metavar='I',
        help='Run ONLY the faultlist entry at 0-based position I, in '
             'injection_id order (the distributed worker entrypoint; QEMU '
             'only). For a drawn faultlist that is the row with '
             'injection_id I+1; a faultlist_csv replay keeps the IDs of '
             'its file, so position I is the (I+1)-th row by injection_id. '
             'Writes a one-row injections.csv under '
             '<out>/injections/<injection_id:04d>/.'
    )

    parser.add_argument(
        '--campaign-id',
        type=str,
        default=None,
        metavar='CID',
        help='Shared campaign id for the distributed path. All --inject-index '
             'jobs of one campaign MUST pass the same CID so they write under '
             'one <output_dir>/<CID>/injections/<I>/ tree; without it each '
             'worker mints its own timestamped dir and the consolidator only '
             'sees its own index.'
    )

    parser.add_argument(
        '--allow-stale',
        action='store_true',
        help='Run against the closest Golden (or replay a faultlist from another '
             'Build) when the matching one is missing. The Provenance records '
             'the difference.'
    )

    parser.add_argument(
        '--golden-key',
        type=str,
        default=None,
        metavar='KEY',
        help='The Golden Record Key this job was planned against. A worker '
             'whose Golden for the campaign has another key refuses before '
             'it injects.'
    )

    parser.add_argument(
        '--resolved',
        type=str,
        default=None,
        metavar='FILE',
        help='The resolved configuration of this run (hfim run writes it): '
             'used instead of resolving the campaign file again.'
    )

    parser.add_argument(
        '--config-digest',
        type=str,
        default=None,
        metavar='DIGEST',
        help='The Configuration Digest this job was planned with; a job whose '
             'configuration resolves to another one refuses before it injects.'
    )

    args = parser.parse_args()

    # One resolution for this process: the run's
    # resolved.json, or the campaign file resolved once here, pinned so the
    # runner, the campaign and its workers all use it. A config that cannot
    # be resolved is reported by the runner below.
    from fim.core.configuration.resolver import (ResolvedFileError, pin, read_resolved,
                                                 resolve)
    options = {"num_workers": args.workers} if args.workers is not None else None
    resolved = None
    try:
        if args.resolved:
            resolved, _ = read_resolved(args.resolved)
        else:
            resolved = resolve(args.config, options)
        pin(args.config, resolved)
    except (ConfigError, ResolvedFileError) as e:
        if args.resolved:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)
    if args.config_digest and resolved is not None and resolved.digest != args.config_digest:
        print(f"ERROR: this job was planned with configuration {args.config_digest}, but "
              f"the campaign resolves to {resolved.digest} here: refused before any "
              f"injection", file=sys.stderr)
        sys.exit(1)

    # Log level: -v, then --log-level, then the config's own log_level, then INFO.
    log_level_str = 'DEBUG' if args.verbose else args.log_level
    if log_level_str is None:
        cfg_level = campaign_spec(resolved).log_level
        log_level_str = (str(cfg_level).upper()
                         if str(cfg_level).upper() in ('DEBUG', 'INFO', 'WARNING', 'ERROR')
                         else 'INFO')
    log_level = getattr(logging, log_level_str)

    # Initialize logging
    initialize_logging(
        level=log_level,
        log_file=args.log_file
    )

    # A Server Job (--campaign-id): its id as the Server names it, for what
    # this process starts to carry (the RTL backend's container names).
    if args.campaign_id and not os.environ.get("HFIM_JOB_ID"):
        os.environ["HFIM_JOB_ID"] = (f"{args.campaign_id}-{args.inject_index:08d}"
                                     if args.inject_index is not None
                                     else f"{args.campaign_id}-campaign")

    try:
        # Create and run campaign
        # --workers is a Command Option of num_workers: the runner and the
        # campaign it creates load the file with it, so a gem5 campaign
        # sees it too.
        runner = CampaignRunner(
            args.config,
            options={"num_workers": args.workers} if args.workers is not None else None)
        runner.run_context.allow_stale = bool(args.allow_stale)
        runner.run_context.expected_golden_key = args.golden_key

        if args.inject_index is not None:
            # Single-injection path: one faultlist index, one row.
            campaign_id = runner.run_single_index(
                args.inject_index, shared_campaign_id=args.campaign_id)
            print()
            print(f"Injection complete: {campaign_id} index={args.inject_index}")
            # The worker scrapes this line; point it at the per-index row so
            # the consolidator gathers one CSV per index.
            print(f"Results: {runner._single_index_csv}")
            print()
            sys.exit(0)

        campaign_id = runner.run(shared_campaign_id=args.campaign_id)

        print()
        print(f"Campaign complete: {campaign_id}")
        print(f"Results: {runner.output_dir}/injections.csv")
        print()

        failure = getattr(runner, "injected_nothing", None)
        if failure:
            # Exit non-zero when every row is infrastructure_failure: such a
            # run measured nothing.
            lines = [ln.strip() for ln in failure.splitlines() if ln.strip()] or [failure]
            said = next((ln for ln in lines if "fatal" in ln.lower()), lines[0])
            print("No fault was injected: every injection is an infrastructure failure, "
                  "a simulator that did not run the fault, not an outcome of it. The first "
                  f"one says: {said[:300]}")
            sys.exit(1)

        sys.exit(0)

    except KeyboardInterrupt:
        # Results are written after the loop, so interrupting a long
        # campaign threw away every injection that had already finished.
        # They are real measurements: keep them, and say how many, so a
        # 900-of-1000 run is a partial result rather than nothing.
        print("\nCampaign interrupted by user", file=sys.stderr)
        try:
            saved = runner.save_partial()
        except Exception as exc:  # a failed rescue must not hide the interrupt
            print(f"could not save partial results: {exc}", file=sys.stderr)
            saved = 0
        if saved:
            print(f"saved {saved} completed injections to "
                  f"{runner.output_dir}/injections.csv", file=sys.stderr)
        sys.exit(130)  # Standard exit code for SIGINT

    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
