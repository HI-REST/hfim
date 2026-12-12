# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Campaign Provenance for FIM.

Generates a self-contained provenance manifest per campaign that cryptographically
binds the result to the exact code, binaries, toolchain, and parameters that
produced it. Each campaign is independent: no chain between campaigns.

The integrity block holds two hashes:

- content_hash is the reproducibility key. It covers everything that decides
  the results (the loaded ELF image, the campaign file, the Golden, the
  toolchain, the parameters, the Input Records) and nothing that records when
  or where the run happened or what it produced: no times, no timestamped
  campaign id, no absolute paths, no host, no outputs. Two runs of the same
  campaign, at any time and in any directory, have the same content_hash, and
  any result difference under the same content_hash is a genuine
  non-determinism bug.
- record_hash covers the whole manifest, so editing any field of the file
  shows. An older manifest has manifest_hash instead, the same hash under
  another name.

Designed with awareness of:
- ISO 26262 Part 8 (tool qualification / traceability)
- DO-178C / DO-330 (tool qualification evidence)
- SLSA provenance attestation schema
- Nix/Bazel content-addressed build identity
"""

import copy
import json
import os

import platform
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from elftools.elf.elffile import ELFFile

from fim.utils.elf_provenance import read_elf_provenance


class ProvenanceError(Exception):
    """Raised when provenance generation or verification fails."""
    pass


def _read_build_record(elf_path: str) -> Optional[Dict[str, Any]]:
    """The <elf>.build.json hfim-sdk 1.4 writes beside the ELF (build time,
    benchmark, git commit and dirty state), or None for an older build."""
    try:
        with open(f"{elf_path}.build.json") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _sha256_file(path: str) -> str:
    """SHA-256 of a file, hex digest. Computed by the Artifact Staleness
    module, the one place hfim hashes an Input."""
    from fim.core.artifacts.hashing import hex_file
    return hex_file(path)


def _sha256_bytes(data: bytes) -> str:
    """SHA-256 of bytes, hex digest."""
    from fim.core.artifacts.hashing import hex_bytes
    return hex_bytes(data)


def _sha256_string(s: str) -> str:
    """SHA-256 of a UTF-8 string, hex digest."""
    return _sha256_bytes(s.encode('utf-8'))


def _elf_image_hash(path: str) -> str:
    """The loaded image of an ELF, `elf-image-v1:<hex>`: the value the
    Golden Record carries for it. Debug information, .comment and the
    build's temporary names do not enter it. A file that is not an ELF
    gives its whole-file `sha256:<hex>`."""
    from fim.core.artifacts.hashing import elf_image_fingerprint
    return elf_image_fingerprint(path)


def _run_version_cmd(binary_path: str, flag: str = "--version") -> str:
    """Run a binary with --version and return first line, or '' on failure."""
    try:
        result = subprocess.run(
            [binary_path, flag],
            capture_output=True, text=True, timeout=5
        )
        output = result.stdout.strip() or result.stderr.strip()
        return output.split('\n')[0] if output else ''
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return ''


def _elf_section_hashes(elf_path: str) -> Dict[str, str]:
    """
    Hash individual ELF sections (.text, .data, .rodata, .bss).

    The .text hash is the code-only identity: it doesn't change when debug
    info or metadata changes, making it more stable than the full-file hash
    for tracking whether the actual code under test changed.
    """
    hashes = {}
    try:
        with open(elf_path, 'rb') as f:
            elf = ELFFile(f)
            for name in ('.text', '.data', '.rodata', '.bss'):
                section = elf.get_section_by_name(name)
                if section is not None:
                    data = section.data()
                    hashes[name] = _sha256_bytes(data)
    except Exception:
        pass
    return hashes


def _elf_entry_point(elf_path: str) -> Optional[int]:
    """Read the ELF entry point address."""
    try:
        with open(elf_path, 'rb') as f:
            elf = ELFFile(f)
            return elf.header.e_entry
    except Exception:
        return None


def _git_info(repo_dir: str) -> Dict[str, Any]:
    """
    Collect git metadata for a directory: commit SHA, dirty flag, branch.
    Returns empty dict if not a git repo.
    """
    info = {}
    try:
        result = subprocess.run(
            ['git', 'rev-parse', 'HEAD'],
            capture_output=True, text=True, timeout=5, cwd=repo_dir
        )
        if result.returncode == 0:
            info['commit'] = result.stdout.strip()

        result = subprocess.run(
            ['git', 'diff', '--quiet', 'HEAD'],
            capture_output=True, timeout=5, cwd=repo_dir
        )
        info['dirty'] = result.returncode != 0

        result = subprocess.run(
            ['git', 'rev-parse', '--abbrev-ref', 'HEAD'],
            capture_output=True, text=True, timeout=5, cwd=repo_dir
        )
        if result.returncode == 0:
            info['branch'] = result.stdout.strip()

    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return info


def _hash_directory_tree(directory: str, extensions: Tuple[str, ...] = ('.py',)) -> str:
    """One SHA-256 over the files with the given extensions under a
    directory, by relative path and content: if any .py file of the core
    changes, this changes."""
    from fim.core.artifacts.hashing import hex_tree
    return hex_tree(directory, extensions)


def _canonical_hash(obj: Any) -> str:
    """Canonical JSON (sorted keys, no whitespace variance), so the hash is
    the same whatever the dict order or the file's formatting."""
    return _sha256_string(json.dumps(obj, sort_keys=True, separators=(',', ':')))


def _compute_record_hash(manifest: Dict[str, Any]) -> str:
    """record_hash: every field of the manifest except the integrity block.
    The manifest_hash of an older manifest is this hash."""
    return _canonical_hash({k: v for k, v in manifest.items() if k != 'integrity'})


# What a manifest records about when or where a run happened, or what it
# produced. None of it decides the results, so content_hash leaves it out.
_NOT_CONTENT_SECTIONS = (
    'integrity',
    'campaign_id',          # timestamped
    'environment',          # the host
    'execution',            # start and end times, injection counts
    'outputs',              # what the run produced, by path
    'campaign_machine',     # the Server and the Submission (Neutral)
    'fleet',                # the merge of a fleet campaign's indices
)
# Backends whose resolved simulator is recorded as toolchain.qemu_resolved,
# as before phase OVP-register (gem5 and hardware have always used that key).
_QEMU_RESOLVED_BACKENDS = frozenset({'qemu', 'gem5', 'gem5-ruby', 'hardware'})

# Fields inside the sections content_hash keeps, as key paths; '*' is every
# key at that level.
_NOT_CONTENT_FIELDS = (
    ('inputs', 'benchmark', 'elf_path'),
    # The whole file carries the build directory and, from older SDKs, the
    # build time: elf_image_sha256 is the program.
    ('inputs', 'benchmark', 'elf_sha256'),
    ('inputs', 'benchmark', 'elf_size_bytes'),
    ('inputs', 'benchmark', 'embedded_provenance'),
    # When the ELF was built and from which commit: true, but not the program.
    ('inputs', 'benchmark', 'build_record'),
    ('inputs', '*', 'path'),
    ('toolchain', 'fim', 'git'),              # the checkout; source_tree_sha256 is its content
    ('toolchain', '*', 'path'),
    ('toolchain', 'python', 'executable'),
    ('toolchain', 'qemu_resolved', 'qemu_path'),
    ('toolchain', 'qemu_resolved', 'gdb_path'),
    ('toolchain', 'qemu_resolved', 'icount_plugin'),
    # A path. The board's properties are in the Golden Record.
    ('parameters', 'board_spec'),
    ('artifacts', 'records', '*', 'created_by'),
    ('artifacts', 'records', '*', 'neutral'),
    ('artifacts', 'faultlist', 'source'),
)


def _drop_field(tree: Any, path: Tuple[str, ...]) -> None:
    if not isinstance(tree, dict):
        return
    head, rest = path[0], path[1:]
    for key in (list(tree) if head == '*' else [head]):
        if key not in tree:
            continue
        if rest:
            _drop_field(tree[key], rest)
        else:
            del tree[key]


def content_view(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """The part of a manifest that content_hash covers: the manifest without
    what records when or where the run happened or what it produced."""
    view = copy.deepcopy({k: v for k, v in manifest.items()
                          if k not in _NOT_CONTENT_SECTIONS})
    for path in _NOT_CONTENT_FIELDS:
        _drop_field(view, path)
    return view


def _compute_content_hash(manifest: Dict[str, Any]) -> str:
    """content_hash, the reproducibility key: see the module docstring."""
    return _canonical_hash(content_view(manifest))


# The Golden files a manifest fingerprints, by their key in
# inputs.golden_run.
GOLDEN_FILES = {
    'trace_json': 'trace.json',
    'expected_output_txt': 'expected_output.txt',
    'observable_state_json': 'observable_state.json',
}


def _golden_dir_to_verify(manifest: Dict[str, Any]) -> Optional[str]:
    """Where verify reads the Golden a manifest recorded: the directory the
    run recorded, else the keyed directory of its Golden in the store. A
    manifest that names neither (written before HFIM recorded them) reads
    the unkeyed golden/<benchmark>. None when the named Golden is not
    reachable: another Golden of the benchmark is not the one recorded."""
    inputs = manifest.get('inputs') or {}
    recorded = (inputs.get('golden_run') or {}).get('path')
    if recorded and os.path.isdir(recorded):
        return recorded
    benchmark = (inputs.get('benchmark') or {}).get('name', '')
    key = (manifest.get('artifacts') or {}).get('golden_key')
    if key and os.path.isdir(os.path.join('golden', benchmark, key)):
        return os.path.join('golden', benchmark, key)
    if recorded or key:
        return None
    return os.path.join('golden', benchmark)


class CampaignProvenance:
    """
    Generates and verifies provenance manifests for fault injection campaigns.

    A provenance manifest is a JSON document that cryptographically binds
    campaign results to the exact inputs, toolchain, and parameters that
    produced them. Each campaign gets its own independent manifest.

    Usage:
        # At campaign start: collect fingerprints
        prov = CampaignProvenance(
            campaign_id="quicksort_dmr_20260423_143052",
            config=loaded_config,
            config_path="fim/configs/quicksort_dmr.yaml",
            elf_path="build/quicksort_dmr/bin/quicksort_dmr.elf",
        )

        # After campaign completes: finalize and save
        prov.finalize(
            results_csv_path="results/.../injections.csv",
            num_completed=998,
            num_failed=2,
        )
        prov.save("results/.../provenance.json")

        # Later: verify
        CampaignProvenance.verify("results/.../provenance.json")
    """

    SCHEMA_VERSION = "fim/provenance/v1"

    def __init__(
        self,
        campaign_id: str,
        config: Dict[str, Any],
        config_path: str,
        elf_path: str,
        golden_dir: Optional[str] = None,
    ):
        """
        Initialize provenance collection. Fingerprints all inputs immediately.

        Args:
            campaign_id: Unique campaign identifier.
            config: Parsed campaign configuration dict.
            config_path: Path to the YAML config file.
            elf_path: Path to the benchmark ELF binary.
            golden_dir: The Golden directory the run is bound to (the
                keyed directory of the artifact store), a Run Fact.
        """
        self.campaign_id = campaign_id
        self.config = config
        # What the record says comes from the Views of the configuration
        # the values the run acted on.
        from fim.campaigns.campaign_view import campaign_spec
        from fim.campaigns.fault_plan import fault_plan
        from fim.core.clock_view import injection_clock
        from fim.core.results_view import results_spec
        self._campaign = campaign_spec(config)
        self._plan = fault_plan(config)
        self._clock = injection_clock(config)
        self._results = results_spec(config)
        self.config_path = config_path
        self.elf_path = elf_path
        self.golden_dir = golden_dir
        self.started_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        self.manifest: Optional[Dict[str, Any]] = None

        # Fingerprint everything at construction time (use-time, not build-time)
        self._input_hashes = self._collect_input_hashes()
        self._toolchain_info = self._collect_toolchain_info()
        self._environment_info = self._collect_environment_info()

    def _collect_input_hashes(self) -> Dict[str, Any]:
        """Hash all input artifacts at the moment they're consumed."""
        inputs: Dict[str, Any] = {}

        # Benchmark ELF
        if os.path.isfile(self.elf_path):
            embedded_prov = read_elf_provenance(self.elf_path)
            inputs['benchmark'] = {
                'name': self._campaign.benchmark or '',
                'elf_path': self.elf_path,
                # The program; elf_sha256 stays as the audit of
                # the exact file.
                'elf_image_sha256': _elf_image_hash(self.elf_path),
                'elf_sha256': _sha256_file(self.elf_path),
                'elf_size_bytes': os.path.getsize(self.elf_path),
                'section_hashes': _elf_section_hashes(self.elf_path),
                'entry_point': _elf_entry_point(self.elf_path),
                'embedded_provenance': embedded_prov,
                # hfim-sdk 1.4 keeps the build time and the git state beside
                # the ELF instead of inside it.
                'build_record': _read_build_record(self.elf_path),
            }

        # Golden run artifacts
        # The golden the campaign actually compares against (golden_dir can
        # point elsewhere, e.g. a per-campaign snapshot on the server).
        golden_dir = self._results.golden_dir_for(self.golden_dir)
        if os.path.isdir(golden_dir):
            golden = {'path': golden_dir}
            for key, name in GOLDEN_FILES.items():
                path = os.path.join(golden_dir, name)
                if os.path.isfile(path):
                    golden[key] = _sha256_file(path)
            inputs['golden_run'] = golden

        # Config file
        if os.path.isfile(self.config_path):
            inputs['config'] = {
                'path': self.config_path,
                'sha256': _sha256_file(self.config_path),
            }
        # Every file the campaign includes, with the hash of the content
        # the resolution read: editing a shared file changes the
        # campaign without touching the campaign file, and a campaign handed
        # to someone else is rebuilt from these same files.
        if self._campaign.included_files:
            inputs['included_files'] = [
                {'path': f.get('path'), 'sha256': f.get('sha256')}
                for f in self._campaign.included_files
            ]

        # QEMU plugin (if icount mode on QEMU). Another backend with an
        # instruction-count clock (OVP) uses no QEMU plugin, so a plugin
        # found on the machine is not its input.
        plugin_path = None
        if self._clock.injection_mode == 'icount' and self._campaign.backend == 'qemu':
            for candidate in [
                # The plugin ships with hfim-sim-qemu; these are the
                # places its image and native install put the .so.
                'fim/plugins/libicount_breakpoint.so',
                '/usr/local/lib/qemu/plugins/libicount_breakpoint.so',
            ]:
                if os.path.isfile(candidate):
                    plugin_path = candidate
                    break
        if plugin_path:
            inputs['qemu_plugin'] = {
                'path': plugin_path,
                'sha256': _sha256_file(plugin_path),
            }

        return inputs

    def _collect_toolchain_info(self) -> Dict[str, Any]:
        """Collect version and hash information for all tools in the chain."""
        import fim
        toolchain: Dict[str, Any] = {}

        # FIM itself
        fim_dir = str(Path(fim.__file__).parent)
        toolchain['fim'] = {
            'version': fim.__version__,
            'source_tree_sha256': _hash_directory_tree(fim_dir),
        }
        git_info = _git_info(os.path.dirname(fim_dir))
        if git_info:
            toolchain['fim']['git'] = git_info

        # QEMU binary
        qemu_path = self._campaign.qemu_path or ''
        if qemu_path and os.path.isfile(qemu_path):
            toolchain['qemu'] = {
                'path': qemu_path,
                'binary_sha256': _sha256_file(qemu_path),
                'version_string': _run_version_cmd(qemu_path),
            }
        elif qemu_path:
            # Remote path: can't hash, record the path
            toolchain['qemu'] = {
                'path': qemu_path,
                'binary_sha256': None,
                'version_string': None,
            }

        # GDB binary
        gdb_path = self._campaign.gdb_path or ''
        if gdb_path and os.path.isfile(gdb_path):
            toolchain['gdb'] = {
                'path': gdb_path,
                'binary_sha256': _sha256_file(gdb_path),
                'version_string': _run_version_cmd(gdb_path),
            }
        elif gdb_path:
            toolchain['gdb'] = {
                'path': gdb_path,
                'binary_sha256': None,
                'version_string': None,
            }

        # Python
        import sys
        toolchain['python'] = {
            'version': sys.version.split()[0],
            'executable': sys.executable,
        }

        return toolchain

    def _collect_environment_info(self) -> Dict[str, Any]:
        """Collect host environment metadata (anonymized where appropriate)."""
        return {
            'platform': platform.system().lower(),
            'arch': platform.machine(),
            'kernel': platform.release(),
            'hostname_sha256': _sha256_string(platform.node()),
        }

    def record_artifacts(self, artifacts: Dict[str, Any]) -> None:
        """The Input Records of the Build, Golden, Checkpoint and Campaign
        Result this run was made from, with their keys, any verdict run
        under --allow-stale, and the faultlist binding. A later comparison names the Inputs that differ."""
        self._artifacts = dict(artifacts)

    def record_simulator(self, resolved: Optional[Dict[str, Any]]) -> None:
        """Record the simulator the campaign actually resolved (binary,
        package, form, plugin). Collected at campaign setup, which runs
        after this object fingerprinted the config, so it is added here."""
        if resolved:
            backend = self._campaign.backend
            if backend in _QEMU_RESOLVED_BACKENDS:
                self._toolchain_info['qemu_resolved'] = dict(resolved)
            else:
                # A backend that is not QEMU's lineage (OVP) records its own
                # runtime under a name that does not say QEMU.
                self._toolchain_info['simulator_resolved'] = dict(resolved, backend=backend)

    def finalize(
        self,
        results_csv_path: Optional[str] = None,
        report_html_path: Optional[str] = None,
        report_tsv_path: Optional[str] = None,
        faultlist_path: Optional[str] = None,
        num_completed: int = 0,
        num_failed: int = 0,
    ) -> Dict[str, Any]:
        """
        Build the final provenance manifest after campaign completion.

        Hashes all output artifacts and computes the integrity block:
        content_hash, the reproducibility key, and record_hash over the
        whole manifest.

        Args:
            results_csv_path: Path to injections.csv (hashed if exists).
            report_html_path: Path to report.html (hashed if exists).
            report_tsv_path: Path to report.tsv (hashed if exists).
            faultlist_path: Path to faultlist.json (hashed if exists).
            num_completed: Number of injections completed successfully.
            num_failed: Number of injections that failed.

        Returns:
            The complete provenance manifest dict.
        """
        completed_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

        # Hash output artifacts
        outputs: Dict[str, Any] = {}
        for label, path in [
            ('injections_csv', results_csv_path),
            ('report_html', report_html_path),
            ('report_tsv', report_tsv_path),
            ('faultlist_json', faultlist_path),
        ]:
            if path and os.path.isfile(path):
                outputs[label] = {
                    'path': path,
                    'sha256': _sha256_file(path),
                }

        # Extract the reproducibility-critical parameters from config
        parameters = {
            'seed': self._campaign.seed,
            'num_injections': self._campaign.num_injections,
            'sampling_with_replacement': self._plan.sampling_with_replacement,
            'fault_model': self._campaign.fault_model,
            'injection_mode': self._clock.injection_mode,
            'target_types': self._campaign.target_types,
            'target_registers': self._plan.target_registers,
            # The width the draw used (registers 64, memory the access size
            # in bits), not a flat 64 for an unstated bit_width.
            'bit_width': self._plan.bit_width,
            'timeout': self._clock.timeout,
        }
        # Free-text labels a campaign file carries for its readers.
        for key, value in (('campaign_name', self._campaign.campaign_name),
                           ('description', self._campaign.description)):
            if value:
                parameters[key] = value
        # The board.yaml the run was configured from, and the QEMU clock it
        # asked for: they change the guest's behaviour without appearing
        # in the campaign file.
        if self._campaign.board_spec:
            parameters['board_spec'] = self._campaign.board_spec
            try:
                from fim.utils.board import icount_args
                clock = icount_args(self.config)
            except ValueError:
                clock = []
            if clock:
                parameters['board_qemu_clock'] = clock
        if self._plan.memory_start is not None:
            parameters['memory_start'] = self._plan.memory_start
            parameters['memory_end'] = self._plan.memory_end

        self.manifest = {
            'schema_version': self.SCHEMA_VERSION,
            'campaign_id': self.campaign_id,
            'inputs': self._input_hashes,
            'toolchain': self._toolchain_info,
            'parameters': parameters,
            'environment': self._environment_info,
            'execution': {
                'started_at': self.started_at,
                'completed_at': completed_at,
                'injections_completed': num_completed,
                'injections_failed': num_failed,
            },
            'outputs': outputs,
            'artifacts': getattr(self, '_artifacts', None) or {},
        }
        # The Campaign Machine of a Server Campaign:
        # the Server, the Submission, the Snapshot and the Core Identity.
        # Neutral: no Record Key reads it. A local run has none.
        from fim.core.artifacts.staleness import campaign_machine
        machine = campaign_machine()
        if machine:
            self.manifest['campaign_machine'] = machine
        # Both hashes leave the integrity block out, so neither covers the
        # other.
        self.manifest['integrity'] = {
            'content_hash': _compute_content_hash(self.manifest),
            'record_hash': _compute_record_hash(self.manifest),
        }

        return self.manifest

    def save(self, path: str) -> str:
        """
        Write the provenance manifest to a JSON file.

        Args:
            path: Output file path.

        Returns:
            The content_hash string, the reproducibility key.

        Raises:
            ProvenanceError: If manifest has not been finalized.
        """
        if self.manifest is None:
            raise ProvenanceError("Call finalize() before save()")

        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(path, 'w') as f:
            json.dump(self.manifest, f, indent=2, sort_keys=False)

        return self.manifest['integrity']['content_hash']

    # ------------------------------------------------------------------
    # Verification
    # ------------------------------------------------------------------

    @staticmethod
    def verify(manifest_path: str) -> Dict[str, Any]:
        """
        Verify a provenance manifest against current state.

        Checks:
        1. Manifest integrity: recompute record_hash (manifest_hash in an
           older manifest) and content_hash, compare.
        2. Input identity: re-hash ELF (its loaded image), golden, config
           and compare.
        3. Toolchain identity: re-hash QEMU/GDB binaries and compare.
        4. Output integrity: re-hash results CSV and compare.

        Args:
            manifest_path: Path to provenance.json.

        Returns:
            Dict with 'passed' (bool), 'checks' (list of check results),
            and 'warnings' (list of non-fatal issues).

        Raises:
            ProvenanceError: If manifest file is invalid.
        """
        try:
            with open(manifest_path, 'r') as f:
                manifest = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            raise ProvenanceError(f"Cannot read manifest: {e}")

        checks = []
        warnings = []

        # 1. Manifest integrity
        integrity = manifest.get('integrity') or {}
        # An older manifest names the same whole-manifest hash
        # manifest_hash.
        name = 'record_hash' if 'record_hash' in integrity else 'manifest_hash'
        recorded_hash = integrity.get(name)
        computed_hash = _compute_record_hash(manifest)
        check_1 = {
            'name': 'manifest_integrity',
            'passed': recorded_hash == computed_hash,
            'detail': (
                f'{name} matches' if recorded_hash == computed_hash
                else f'MISMATCH: recorded={recorded_hash}, computed={computed_hash}'
            ),
        }
        checks.append(check_1)
        if 'content_hash' in integrity:
            recorded_content = integrity['content_hash']
            computed_content = _compute_content_hash(manifest)
            checks.append({
                'name': 'content_hash',
                'passed': recorded_content == computed_content,
                'detail': (
                    'content_hash matches' if recorded_content == computed_content
                    else f'MISMATCH: recorded={recorded_content}, computed={computed_content}'
                ),
            })
        else:
            warnings.append('no content_hash: this manifest predates the reproducibility '
                            'key, and its manifest_hash covers times and paths')

        # 2. Input identity
        inputs = manifest.get('inputs', {})

        # ELF: its loaded image decides what ran. An older manifest has
        # only the whole-file hash.
        benchmark = inputs.get('benchmark', {})
        elf_path = benchmark.get('elf_path', '')
        if elf_path and os.path.isfile(elf_path):
            if benchmark.get('elf_image_sha256'):
                what, recorded = 'loaded image', benchmark['elf_image_sha256']
                current_hash = _elf_image_hash(elf_path)
            else:
                what, recorded = 'file', benchmark.get('elf_sha256', '')
                current_hash = _sha256_file(elf_path)
            passed = current_hash == recorded
            checks.append({
                'name': 'benchmark_elf',
                'passed': passed,
                'detail': (
                    f'{elf_path}: {what} matches' if passed
                    else f'{elf_path}: MISMATCH (ELF was recompiled or replaced)'
                ),
            })
            if (passed and what == 'loaded image' and benchmark.get('elf_sha256')
                    and _sha256_file(elf_path) != benchmark['elf_sha256']):
                warnings.append(f'{elf_path} is another file with the same loaded image '
                                f'(rebuilt: only debug information or build metadata differ)')
        elif elf_path:
            warnings.append(f'ELF not found at {elf_path}, cannot verify')

        # ELF embedded provenance cross-check
        # Verify the commit baked into the binary matches the manifest record
        recorded_embedded = benchmark.get('embedded_provenance')
        if elf_path and os.path.isfile(elf_path):
            current_embedded = read_elf_provenance(elf_path)
            if current_embedded and recorded_embedded:
                emb_commit = current_embedded.get('git_commit', '')
                rec_commit = recorded_embedded.get('git_commit', '')
                passed = emb_commit == rec_commit
                checks.append({
                    'name': 'elf_embedded_provenance',
                    'passed': passed,
                    'detail': (
                        f'Embedded commit {emb_commit[:8]}: matches manifest record'
                        if passed
                        else f'Embedded commit {emb_commit[:8]} != manifest record {rec_commit[:8]} (ELF was rebuilt)'
                    ),
                })
            elif current_embedded and not recorded_embedded:
                warnings.append(
                    f'ELF has embedded provenance (commit {current_embedded.get("git_commit", "?")[:8]}) '
                    f'but manifest was generated before provenance embedding was enabled'
                )
            elif not current_embedded and recorded_embedded:
                warnings.append(
                    'Manifest records embedded provenance but current ELF has no '
                    '.fim_provenance section (was it stripped?)'
                )

        # Config
        # The campaign file's entry in the record (its path and hash).
        campaign_file = inputs.get('config', {})
        config_path = campaign_file.get('path', '')
        if config_path and os.path.isfile(config_path):
            current_hash = _sha256_file(config_path)
            recorded = campaign_file.get('sha256', '')
            passed = current_hash == recorded
            checks.append({
                'name': 'config_yaml',
                'passed': passed,
                'detail': (
                    f'{config_path}: matches' if passed
                    else f'{config_path}: MISMATCH (config was edited since campaign)'
                ),
            })

        # Golden run: the directory the run recorded, else the keyed
        # directory of its Golden in the store, else (older manifests) the
        # unkeyed golden/<benchmark>.
        golden = inputs.get('golden_run', {})
        golden_dir = _golden_dir_to_verify(manifest)
        if golden_dir is None and any(k in GOLDEN_FILES for k in golden):
            warnings.append(
                'Golden run not reachable: neither the recorded directory '
                f"{golden.get('path') or '(none)'} nor its keyed directory "
                'in golden/ exists here')
        for artifact_key, recorded_hash in golden.items():
            filename = GOLDEN_FILES.get(artifact_key)
            if filename is None or golden_dir is None:
                continue
            golden_path = os.path.join(golden_dir, filename)
            if os.path.isfile(golden_path):
                current_hash = _sha256_file(golden_path)
                passed = current_hash == recorded_hash
                checks.append({
                    'name': f'golden_{artifact_key}',
                    'passed': passed,
                    'detail': (
                        f'{golden_path}: matches' if passed
                        else f'{golden_path}: MISMATCH (golden run was re-executed)'
                    ),
                })
            else:
                warnings.append(f'Golden artifact not found: {golden_path}')

        # 3. Toolchain identity
        toolchain = manifest.get('toolchain', {})
        for tool_name in ('qemu', 'gdb'):
            tool_info = toolchain.get(tool_name, {})
            tool_path = tool_info.get('path', '')
            recorded_hash = tool_info.get('binary_sha256')
            if tool_path and recorded_hash and os.path.isfile(tool_path):
                current_hash = _sha256_file(tool_path)
                passed = current_hash == recorded_hash
                checks.append({
                    'name': f'toolchain_{tool_name}',
                    'passed': passed,
                    'detail': (
                        f'{tool_name}: matches' if passed
                        else f'{tool_name}: MISMATCH ({tool_name} binary was updated)'
                    ),
                })
            elif tool_path and recorded_hash:
                warnings.append(f'{tool_name} binary not found at {tool_path}')

        # FIM source tree
        fim_info = toolchain.get('fim', {})
        if fim_info.get('source_tree_sha256'):
            import fim as fim_pkg
            fim_dir = str(Path(fim_pkg.__file__).parent)
            current_hash = _hash_directory_tree(fim_dir)
            recorded = fim_info['source_tree_sha256']
            passed = current_hash == recorded
            checks.append({
                'name': 'fim_source',
                'passed': passed,
                'detail': (
                    'FIM source tree: matches' if passed
                    else 'FIM source tree: MISMATCH (FIM code changed since campaign)'
                ),
            })

        # 4. Output integrity. A run writes provenance.json next to its
        # outputs, so the outputs checked are the ones beside the manifest
        # being verified (a copied or fetched campaign directory included),
        # not the producer's files at the recorded path. Only a manifest
        # kept apart from its outputs reads the recorded path. An output
        # found in neither place fails: the manifest cannot vouch for it.
        outputs = manifest.get('outputs', {})
        here = os.path.dirname(os.path.abspath(manifest_path))
        for artifact_name, artifact_info in outputs.items():
            recorded_path = artifact_info.get('path', '')
            recorded_hash = artifact_info.get('sha256', '')
            if not recorded_path:
                continue
            out_path = os.path.join(here, os.path.basename(recorded_path))
            if not os.path.isfile(out_path) and os.path.isfile(recorded_path):
                out_path = recorded_path
            if os.path.isfile(out_path):
                passed = _sha256_file(out_path) == recorded_hash
                detail = (f'{artifact_name}: matches' if passed
                          else f'{artifact_name}: MISMATCH (result file was modified)')
            else:
                passed = False
                detail = (f'{artifact_name}: MISSING (not beside the manifest, '
                          f'nor at {recorded_path})')
            checks.append({'name': f'output_{artifact_name}', 'passed': passed,
                           'detail': detail})

        all_passed = all(c['passed'] for c in checks)
        return {
            'passed': all_passed,
            'checks': checks,
            'warnings': warnings,
            'content_hash': integrity.get('content_hash'),
            'record_hash': integrity.get('record_hash') or integrity.get('manifest_hash'),
        }

    @staticmethod
    def format_verification(result: Dict[str, Any]) -> str:
        """
        Format verification result as human-readable text.

        Args:
            result: Dict from verify().

        Returns:
            Multi-line string suitable for terminal output.
        """
        lines = []
        lines.append("PROVENANCE VERIFICATION")
        lines.append("=" * 60)

        for i, check in enumerate(result['checks'], 1):
            status = "PASS" if check['passed'] else "FAIL"
            lines.append(f"[{i}/{len(result['checks'])}] {check['name']:.<40s} {status}")
            lines.append(f"      {check['detail']}")

        if result['warnings']:
            lines.append("")
            lines.append("WARNINGS:")
            for w in result['warnings']:
                lines.append(f"  - {w}")

        lines.append("")
        verdict = "TRUSTWORTHY" if result['passed'] else "VERIFICATION FAILED"
        lines.append(f"VERDICT: {verdict}")
        lines.append(f"Content hash: {result.get('content_hash') or 'N/A'}")
        lines.append(f"Record hash: {result.get('record_hash') or 'N/A'}")
        lines.append("=" * 60)

        return '\n'.join(lines)
