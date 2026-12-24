# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for the CampaignProvenance module.

Tests verify:
- Input artifact fingerprinting (ELF, golden, config)
- Manifest generation with all required fields
- Record hash determinism, and the content hash as the reproducibility key
  (same inputs = same content hash)
- Verification pass/fail logic
- Tamper detection (modified files detected)
"""

import json
import os
import tempfile
import shutil

import pytest

from fim.utils.provenance import (
    CampaignProvenance,
    ProvenanceError,
    _sha256_file,
    _sha256_string,
    _compute_record_hash,
    _elf_section_hashes,
    _hash_directory_tree,
)


@pytest.fixture
def tmp_campaign(tmp_path):
    """Create a minimal campaign directory structure for testing."""
    # Create a fake ELF file (not a real ELF, just for hash testing)
    elf_dir = tmp_path / "build" / "test_bench" / "bin"
    elf_dir.mkdir(parents=True)
    elf_path = elf_dir / "test_bench.elf"
    elf_path.write_bytes(b'\x7fELF' + b'\x00' * 100)

    # Create a golden run directory
    golden_dir = tmp_path / "golden" / "test_bench"
    golden_dir.mkdir(parents=True)
    (golden_dir / "trace.json").write_text('{"total_instructions": 1000}')
    (golden_dir / "expected_output.txt").write_text("Hello World\n")

    # Create a config file
    config_dir = tmp_path / "fim" / "configs"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "test.yaml"
    config_path.write_text("benchmark: test_bench\nseed: 42\n")

    # Create a results directory
    results_dir = tmp_path / "results" / "test_campaign_001"
    results_dir.mkdir(parents=True)

    # Create fake result files
    (results_dir / "injections.csv").write_text("injection_id,outcome\n1,masked\n")
    (results_dir / "faultlist.json").write_text('{"faults": []}')

    # Create a minimal FIM source tree for hashing
    fim_src = tmp_path / "fim"
    (fim_src / "__init__.py").write_text('__version__ = "0.1.0"')

    return {
        'root': tmp_path,
        'elf_path': str(elf_path),
        'golden_dir': str(golden_dir),
        'config_path': str(config_path),
        'results_dir': str(results_dir),
    }


@pytest.fixture
def sample_config():
    """Return a minimal config dict."""
    return {
        'benchmark': 'test_bench',
        'seed': 42,
        'num_injections': 100,
        'fault_model': 'single_bit_flip',
        'injection_mode': 'icount',
        'target_types': ['register'],
        'target_registers': ['x1', 'x5', 'x10'],
        'bit_width': 64,
        'timeout': 30,
        'qemu_path': '/nonexistent/qemu',
        'gdb_path': '/nonexistent/gdb',
    }


class TestHashUtilities:
    """Test low-level hashing functions."""

    def test_sha256_file(self, tmp_path):
        f = tmp_path / "test.bin"
        f.write_bytes(b"deterministic content")
        h1 = _sha256_file(str(f))
        h2 = _sha256_file(str(f))
        assert h1 == h2
        assert len(h1) == 64  # hex sha256

    def test_sha256_file_different_content(self, tmp_path):
        f1 = tmp_path / "a.bin"
        f2 = tmp_path / "b.bin"
        f1.write_bytes(b"content A")
        f2.write_bytes(b"content B")
        assert _sha256_file(str(f1)) != _sha256_file(str(f2))

    def test_sha256_string_determinism(self):
        h1 = _sha256_string("hello")
        h2 = _sha256_string("hello")
        assert h1 == h2

    def test_hash_directory_tree_determinism(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1")
        (tmp_path / "b.py").write_text("y = 2")
        h1 = _hash_directory_tree(str(tmp_path))
        h2 = _hash_directory_tree(str(tmp_path))
        assert h1 == h2

    def test_hash_directory_tree_detects_changes(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1")
        h1 = _hash_directory_tree(str(tmp_path))
        (tmp_path / "a.py").write_text("x = 2")
        h2 = _hash_directory_tree(str(tmp_path))
        assert h1 != h2

    def test_hash_directory_tree_detects_new_files(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1")
        h1 = _hash_directory_tree(str(tmp_path))
        (tmp_path / "b.py").write_text("y = 2")
        h2 = _hash_directory_tree(str(tmp_path))
        assert h1 != h2


class TestRecordHash:
    """Test record hash computation (the manifest_hash of older manifests)."""

    def test_record_hash_determinism(self):
        manifest = {
            'schema_version': 'v1',
            'campaign_id': 'test',
            'inputs': {'elf': 'abc123'},
            'integrity': {'record_hash': None},
        }
        h1 = _compute_record_hash(manifest)
        h2 = _compute_record_hash(manifest)
        assert h1 == h2

    def test_record_hash_ignores_integrity_field(self):
        m1 = {
            'schema_version': 'v1',
            'data': 'same',
            'integrity': {'record_hash': 'old_hash'},
        }
        m2 = {
            'schema_version': 'v1',
            'data': 'same',
            'integrity': {'manifest_hash': 'different_hash', 'content_hash': 'x'},
        }
        assert _compute_record_hash(m1) == _compute_record_hash(m2)

    def test_record_hash_changes_with_data(self):
        m1 = {'data': 'A', 'integrity': {'record_hash': None}}
        m2 = {'data': 'B', 'integrity': {'record_hash': None}}
        assert _compute_record_hash(m1) != _compute_record_hash(m2)


class TestCampaignProvenance:
    """Test the CampaignProvenance class."""

    def test_construction_collects_hashes(self, tmp_campaign, sample_config):
        """Provenance object should fingerprint inputs at construction."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        assert prov._input_hashes.get('benchmark', {}).get('elf_sha256')
        assert prov._input_hashes.get('config', {}).get('sha256')
        assert prov._input_hashes.get('golden_run')

    def test_finalize_produces_complete_manifest(self, tmp_campaign, sample_config):
        """Finalized manifest should contain all required sections."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        manifest = prov.finalize(
            results_csv_path=os.path.join(tmp_campaign['results_dir'], 'injections.csv'),
            faultlist_path=os.path.join(tmp_campaign['results_dir'], 'faultlist.json'),
            num_completed=98,
            num_failed=2,
        )

        assert manifest['schema_version'] == 'fim/provenance/v1'
        assert manifest['campaign_id'] == 'test_001'
        assert 'inputs' in manifest
        assert 'toolchain' in manifest
        assert 'parameters' in manifest
        assert 'environment' in manifest
        assert 'execution' in manifest
        assert 'outputs' in manifest
        assert 'integrity' in manifest
        assert manifest['integrity']['content_hash'] is not None
        assert manifest['integrity']['record_hash'] is not None

    def test_finalize_records_parameters(self, tmp_campaign, sample_config):
        """Parameters section should contain reproducibility-critical fields."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        manifest = prov.finalize(num_completed=100)
        params = manifest['parameters']

        assert params['seed'] == 42
        assert params['num_injections'] == 100
        assert params['fault_model'] == 'single_bit_flip'
        assert params['target_types'] == ['register']
        assert params['bit_width'] == 64

    def test_finalize_records_execution(self, tmp_campaign, sample_config):
        """Execution section should record timing and counts."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        manifest = prov.finalize(num_completed=98, num_failed=2)

        assert manifest['execution']['injections_completed'] == 98
        assert manifest['execution']['injections_failed'] == 2
        assert manifest['execution']['started_at']
        assert manifest['execution']['completed_at']

    def test_save_and_load(self, tmp_campaign, sample_config):
        """Saved manifest should be loadable and identical."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        prov.finalize(
            results_csv_path=os.path.join(tmp_campaign['results_dir'], 'injections.csv'),
            num_completed=100,
        )

        out_path = os.path.join(tmp_campaign['results_dir'], 'provenance.json')
        content_hash = prov.save(out_path)

        with open(out_path, 'r') as f:
            loaded = json.load(f)

        assert loaded['integrity']['content_hash'] == content_hash
        assert loaded['campaign_id'] == 'test_001'

    def test_save_before_finalize_raises(self, tmp_campaign, sample_config):
        """Calling save() before finalize() should raise."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        with pytest.raises(ProvenanceError):
            prov.save('/tmp/test.json')

    def test_same_inputs_same_content_hash(self, tmp_campaign, sample_config):
        """Two provenance objects with identical inputs should produce the same
        content hash, the reproducibility key: it leaves timestamps out."""
        os.chdir(tmp_campaign['root'])

        prov1 = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        m1 = prov1.finalize(num_completed=100)

        prov2 = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        m2 = prov2.finalize(num_completed=100)

        # Input hashes should be identical (same files, same content)
        assert m1['inputs'] == m2['inputs']
        assert m1['parameters'] == m2['parameters']
        assert m1['integrity']['content_hash'] == m2['integrity']['content_hash']

    def test_different_elf_different_hash(self, tmp_campaign, sample_config):
        """Changing the ELF binary should change the input hashes."""
        os.chdir(tmp_campaign['root'])

        prov1 = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        elf_hash_1 = prov1._input_hashes['benchmark']['elf_sha256']

        # Modify the ELF
        with open(tmp_campaign['elf_path'], 'ab') as f:
            f.write(b'\xff' * 10)

        prov2 = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        elf_hash_2 = prov2._input_hashes['benchmark']['elf_sha256']

        assert elf_hash_1 != elf_hash_2


class TestProvenanceVerification:
    """Test the verify() static method."""

    def _create_and_save_provenance(self, tmp_campaign, sample_config):
        """Helper: create, finalize, and save a provenance manifest."""
        os.chdir(tmp_campaign['root'])
        prov = CampaignProvenance(
            campaign_id='test_001',
            config=sample_config,
            config_path=tmp_campaign['config_path'],
            elf_path=tmp_campaign['elf_path'],
        )
        csv_path = os.path.join(tmp_campaign['results_dir'], 'injections.csv')
        faultlist_path = os.path.join(tmp_campaign['results_dir'], 'faultlist.json')
        prov.finalize(
            results_csv_path=csv_path,
            faultlist_path=faultlist_path,
            num_completed=100,
        )
        manifest_path = os.path.join(tmp_campaign['results_dir'], 'provenance.json')
        prov.save(manifest_path)
        return manifest_path

    def test_verify_passes_on_unmodified(self, tmp_campaign, sample_config):
        """Verification should pass when nothing has changed."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)
        result = CampaignProvenance.verify(manifest_path)
        assert result['passed'] is True
        assert all(c['passed'] for c in result['checks'])

    def test_verify_detects_manifest_tampering(self, tmp_campaign, sample_config):
        """Modifying the manifest file should fail integrity check."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)

        # Tamper with the manifest
        with open(manifest_path, 'r') as f:
            data = json.load(f)
        data['campaign_id'] = 'tampered_id'
        with open(manifest_path, 'w') as f:
            json.dump(data, f)

        result = CampaignProvenance.verify(manifest_path)
        integrity_check = next(c for c in result['checks'] if c['name'] == 'manifest_integrity')
        assert integrity_check['passed'] is False

    def test_verify_detects_elf_change(self, tmp_campaign, sample_config):
        """Recompiling the ELF should be detected."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)

        # "Recompile" the ELF
        with open(tmp_campaign['elf_path'], 'wb') as f:
            f.write(b'\x7fELF' + b'\xff' * 100)

        result = CampaignProvenance.verify(manifest_path)
        elf_check = next(
            (c for c in result['checks'] if c['name'] == 'benchmark_elf'), None
        )
        assert elf_check is not None
        assert elf_check['passed'] is False

    def test_verify_detects_config_change(self, tmp_campaign, sample_config):
        """Editing the config file should be detected."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)

        # Edit the config
        with open(tmp_campaign['config_path'], 'a') as f:
            f.write("\nextra_field: true\n")

        result = CampaignProvenance.verify(manifest_path)
        config_check = next(
            (c for c in result['checks'] if c['name'] == 'config_yaml'), None
        )
        assert config_check is not None
        assert config_check['passed'] is False

    def test_verify_detects_result_tampering(self, tmp_campaign, sample_config):
        """Modifying the results CSV should be detected."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)

        # Tamper with results
        csv_path = os.path.join(tmp_campaign['results_dir'], 'injections.csv')
        with open(csv_path, 'a') as f:
            f.write("2,sdc\n")

        result = CampaignProvenance.verify(manifest_path)
        csv_check = next(
            (c for c in result['checks'] if c['name'] == 'output_injections_csv'), None
        )
        assert csv_check is not None
        assert csv_check['passed'] is False

    def test_verify_detects_golden_change(self, tmp_campaign, sample_config):
        """Re-running the golden run should be detected."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)

        # "Re-run" golden
        golden_trace = os.path.join(
            tmp_campaign['root'], 'golden', 'test_bench', 'trace.json'
        )
        with open(golden_trace, 'w') as f:
            f.write('{"total_instructions": 9999}')

        result = CampaignProvenance.verify(manifest_path)
        golden_check = next(
            (c for c in result['checks'] if 'golden' in c['name']), None
        )
        assert golden_check is not None
        assert golden_check['passed'] is False

    def test_format_verification_output(self, tmp_campaign, sample_config):
        """format_verification should produce readable output."""
        manifest_path = self._create_and_save_provenance(tmp_campaign, sample_config)
        result = CampaignProvenance.verify(manifest_path)
        output = CampaignProvenance.format_verification(result)

        assert 'PROVENANCE VERIFICATION' in output
        assert 'VERDICT' in output
        assert 'TRUSTWORTHY' in output

    def test_verify_missing_manifest(self):
        """Verifying a nonexistent file should raise."""
        with pytest.raises(ProvenanceError):
            CampaignProvenance.verify('/nonexistent/provenance.json')

    def test_verify_invalid_json(self, tmp_path):
        """Verifying a corrupt manifest should raise."""
        bad = tmp_path / "provenance.json"
        bad.write_text("{invalid json")
        with pytest.raises(ProvenanceError):
            CampaignProvenance.verify(str(bad))


class TestKeyedGolden:
    """A campaign is bound to golden/<benchmark>/<key>, not to the flat
    golden/<benchmark> an older core left behind."""

    KEY = '0123456789abcdef'
    FILES = {
        'trace_json': ('trace.json', '{"golden_execution_time": 1.5}'),
        'expected_output_txt': ('expected_output.txt', 'keyed\n'),
        'expected_output_streams_json': ('expected_output_streams.json', '{"uart0": "keyed"}'),
        'observable_state_json': ('observable_state.json', '{"result": "2a"}'),
    }

    def _run(self, tmp_campaign, sample_config, monkeypatch):
        monkeypatch.chdir(tmp_campaign['root'])
        keyed = tmp_campaign['root'] / 'golden' / 'test_bench' / self.KEY
        keyed.mkdir(exist_ok=True)
        for name, text in self.FILES.values():
            (keyed / name).write_text(text)
        prov = CampaignProvenance('test_001', sample_config, tmp_campaign['config_path'],
                                  tmp_campaign['elf_path'])
        prov.record_artifacts({'records': {}, 'golden_key': self.KEY, 'golden_dir': str(keyed)})
        prov.finalize(num_completed=1)
        path = os.path.join(tmp_campaign['results_dir'], 'provenance.json')
        prov.save(path)
        return keyed, path, prov.manifest

    def test_the_bound_golden_is_the_one_hashed(self, tmp_campaign, sample_config, monkeypatch):
        keyed, _, manifest = self._run(tmp_campaign, sample_config, monkeypatch)
        assert manifest['inputs']['golden_run'] == {
            entry: _sha256_file(str(keyed / name)) for entry, (name, _) in self.FILES.items()}

    def test_verify_reads_the_bound_golden(self, tmp_campaign, sample_config, monkeypatch):
        keyed, path, _ = self._run(tmp_campaign, sample_config, monkeypatch)
        checks = {c['name']: c['passed'] for c in CampaignProvenance.verify(path)['checks']}
        for entry in self.FILES:
            assert checks[f'golden_{entry}'] is True
        (keyed / 'observable_state.json').write_text('{"result": "2b"}')
        (tmp_campaign['root'] / 'golden' / 'test_bench' / 'trace.json').write_text('{}')
        checks = {c['name']: c['passed'] for c in CampaignProvenance.verify(path)['checks']}
        assert checks['golden_observable_state_json'] is False
        assert checks['golden_trace_json'] is True, 'the flat golden is not the one it used'

    def test_content_hash_ignores_how_long_the_golden_took(self, tmp_campaign, sample_config,
                                                           monkeypatch):
        """The same Golden measured again, elsewhere, is the same content."""
        def content():
            return self._run(tmp_campaign, sample_config,
                             monkeypatch)[2]['integrity']['content_hash']
        first = content()
        monkeypatch.setitem(self.FILES, 'trace_json',
                            ('trace.json', '{"golden_execution_time": 1.7}'))
        assert content() == first
        monkeypatch.setitem(self.FILES, 'expected_output_txt', ('expected_output.txt', 'other\n'))
        assert content() != first
