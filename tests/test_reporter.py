# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for FIM results reporter.

This module tests the CampaignReporter class and report generation functionality.
"""

import csv
import json
import os
import tempfile
import shutil
from pathlib import Path

import pytest

from fim.analysis.reporter import CampaignReporter, ReporterError, generate_report


@pytest.fixture
def temp_results_dir():
    """Create temporary results directory for testing."""
    tmpdir = tempfile.mkdtemp()
    yield tmpdir
    shutil.rmtree(tmpdir)


@pytest.fixture
def mock_campaign_data(temp_results_dir):
    """Create mock campaign data for testing."""
    campaign_id = "test_campaign_20260203_120000_000000"
    campaign_dir = os.path.join(temp_results_dir, campaign_id)
    os.makedirs(campaign_dir)

    # Create mock metadata
    metadata = {
        'campaign_id': campaign_id,
        'config_path': 'fim/configs/test.yaml',
        'benchmark': 'test_benchmark',
        'seed': 42,
        'num_injections': 10,
        'fault_model': 'single_bit_flip',
        'target_types': ['register'],
        'detection_string': 'MISMATCH',
        'completed_at': '2026-02-03 12:00:00',
        'statistics': {
            'total': 10,
            'masked': {'count': 4, 'percentage': 40.0},
            'sdc': {'count': 2, 'percentage': 20.0},
            'detected': {'count': 3, 'percentage': 30.0},
            'crash': {'count': 1, 'percentage': 10.0},
            'timeout': {'count': 0, 'percentage': 0.0},
            'unknown': {'count': 0, 'percentage': 0.0},
            'dmr_effectiveness': 60.0,
        }
    }

    metadata_path = os.path.join(campaign_dir, 'metadata.json')
    with open(metadata_path, 'w') as f:
        json.dump(metadata, f, indent=2)

    # Create mock injections CSV
    injections = [
        {
            'injection_id': i,
            'timestamp': '2026-02-03T12:00:00',
            'instruction_count': 1000 + i * 100,
            'target_type': 'register',
            'target_name': f'x{10 + i}',
            'original_value': f'0x{i * 100:x}',
            'faulty_value': f'0x{i * 100 + 1:x}',
            'bit_position': i % 32,
            'outcome': ['masked', 'sdc', 'detected', 'crash', 'masked',
                       'sdc', 'detected', 'masked', 'detected', 'masked'][i],
            'execution_time': '0.123',
            'error_message': 'crash error' if i == 3 else '',
        }
        for i in range(10)
    ]

    csv_path = os.path.join(campaign_dir, 'injections.csv')
    with open(csv_path, 'w', newline='') as f:
        fieldnames = list(injections[0].keys())
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(injections)

    return {
        'results_dir': temp_results_dir,
        'campaign_id': campaign_id,
        'campaign_dir': campaign_dir,
        'metadata': metadata,
        'injections': injections,
    }


def _campaign(results_dir, outcomes, state_match=None):
    """A campaign directory with these outcomes, as the runner writes one."""
    from fim.analysis.classifier import outcome_statistics
    out = Path(results_dir) / "cid"
    out.mkdir()
    (out / "metadata.json").write_text(json.dumps(
        {"campaign_id": "cid", "statistics": outcome_statistics(outcomes)}))
    with open(out / "injections.csv", "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["injection_id", "instruction_count", "outcome", "state_match"])
        for i, o in enumerate(outcomes):
            writer.writerow([i + 1, i, o, (state_match or {}).get(i, "")])
    return CampaignReporter("cid", results_dir)


def test_chart_and_cards_share_the_valid_rows(temp_results_dir):
    outcomes = (["masked"] * 40 + ["sdc"] * 10 + ["latent_clean"] * 40 + ["unknown"] * 7
                + ["infrastructure_failure"] * 3)
    reporter = _campaign(temp_results_dir, outcomes)
    html = Path(reporter.generate_report()).read_text()
    chart = reporter._get_outcome_data_for_chart()
    slices = dict(zip(chart["labels"], zip(chart["values"], chart["percentages"])))
    # 10 of 90 valid rows, not 10 of the 60 the chart used to draw.
    assert slices == {"SDC": (10, "11.1"), "MASKED": (40, "44.4"), "LATENT_CLEAN": (40, "44.4")}
    assert sum(chart["values"]) == reporter.statistics["valid_total"]
    assert len(set(chart["colors"])) == 3
    assert "chartPercentages[context.dataIndex]" in html
    # The same figures on the cards, one of them for latent_clean.
    assert html.count('<div class="stat-percentage">44.4%</div>') == 2
    assert '<div class="stat-percentage">11.1%</div>' in html
    assert '<div class="stat-label">latent clean</div>' in html
    assert "3 infrastructure_failure, 7 unknown." in html


def test_state_match_column_reads_the_csv_text(temp_results_dir):
    reporter = _campaign(temp_results_dir, ["sdc"] * 3, {0: "False", 1: "True"})
    html = Path(reporter.generate_report()).read_text()
    rows = html.split("<tbody>")[1].split("</tbody>")[0].split("</tr>")[:3]
    cells = [r.split("<td>")[-1].split("</td>")[0] for r in rows]
    assert cells == ["No", "Yes", "-"]


class TestCampaignReporter:
    """Tests for CampaignReporter class."""

    def test_init_valid_campaign(self, mock_campaign_data):
        """Test reporter initialization with valid campaign."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        assert reporter.campaign_id == mock_campaign_data['campaign_id']
        assert reporter.results_dir == mock_campaign_data['results_dir']
        assert os.path.exists(reporter.campaign_dir)

    def test_init_nonexistent_campaign(self, temp_results_dir):
        """Test reporter initialization with nonexistent campaign."""
        with pytest.raises(ReporterError, match="Campaign results not found"):
            CampaignReporter(
                campaign_id="nonexistent_campaign",
                results_dir=temp_results_dir
            )

    def test_load_metadata(self, mock_campaign_data):
        """Test metadata loading."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )
        reporter._load_metadata()

        assert reporter.metadata is not None
        assert reporter.metadata['benchmark'] == 'test_benchmark'
        assert reporter.metadata['seed'] == 42
        assert reporter.metadata['statistics']['total'] == 10

    def test_load_metadata_missing_file(self, mock_campaign_data):
        """Test metadata loading with missing file."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Remove metadata file
        os.remove(reporter.metadata_json)

        with pytest.raises(ReporterError, match="Metadata file not found"):
            reporter._load_metadata()

    def test_load_metadata_invalid_json(self, mock_campaign_data):
        """Test metadata loading with invalid JSON."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Write invalid JSON
        with open(reporter.metadata_json, 'w') as f:
            f.write("not valid json {")

        with pytest.raises(ReporterError, match="Invalid JSON"):
            reporter._load_metadata()

    def test_load_injections(self, mock_campaign_data):
        """Test injections CSV loading."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )
        reporter._load_injections()

        assert len(reporter.injections) == 10
        assert reporter.injections[0]['target_type'] == 'register'
        assert reporter.injections[0]['target_name'] == 'x10'

    def test_load_injections_missing_file(self, mock_campaign_data):
        """Test injections loading with missing file."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Remove CSV file
        os.remove(reporter.injections_csv)

        with pytest.raises(ReporterError, match="Injections CSV not found"):
            reporter._load_injections()

    def test_get_top_sdc_injections(self, mock_campaign_data):
        """Test extraction of top SDC-causing injections."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )
        reporter._load_injections()

        top_sdc = reporter._get_top_sdc_injections(limit=5)

        # Should have 2 SDC injections (injection_id 1 and 5)
        assert len(top_sdc) == 2
        assert all(inj['outcome'] == 'sdc' for inj in top_sdc)

        # Should be sorted by instruction count
        assert top_sdc[0]['injection_id'] == '1'
        assert top_sdc[1]['injection_id'] == '5'

    def test_get_top_sdc_no_sdc(self, mock_campaign_data):
        """Test top SDC extraction when no SDC injections exist."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Load injections and change all outcomes to masked
        reporter._load_injections()
        for inj in reporter.injections:
            inj['outcome'] = 'masked'

        top_sdc = reporter._get_top_sdc_injections()

        assert len(top_sdc) == 0

    def test_get_outcome_data_for_chart(self, mock_campaign_data):
        """Test chart data preparation."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )
        reporter._load_metadata()
        reporter.statistics = reporter.metadata['statistics']

        chart_data = reporter._get_outcome_data_for_chart()

        assert 'labels' in chart_data
        assert 'values' in chart_data
        assert 'colors' in chart_data

        # Should include outcomes that occurred (masked, sdc, detected, crash)
        assert 'SDC' in chart_data['labels']
        assert 'MASKED' in chart_data['labels']
        assert 'DETECTED' in chart_data['labels']
        assert 'CRASH' in chart_data['labels']

        # Should not include timeout (0 count)
        assert 'TIMEOUT' not in chart_data['labels']

        # Check counts match
        sdc_idx = chart_data['labels'].index('SDC')
        assert chart_data['values'][sdc_idx] == 2

    def test_generate_report_success(self, mock_campaign_data):
        """Test successful HTML report generation."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        report_path = reporter.generate_report()

        assert os.path.exists(report_path)
        assert report_path == reporter.report_html

        # Verify HTML content
        with open(report_path, 'r', encoding='utf-8') as f:
            html_content = f.read()

        # Check for expected content
        assert '<!DOCTYPE html>' in html_content
        assert mock_campaign_data['campaign_id'] in html_content
        assert 'test_benchmark' in html_content
        assert 'single_bit_flip' in html_content
        assert '60.0' in html_content  # DMR effectiveness
        assert 'chart.js' in html_content.lower()  # Chart library loaded

    def test_generate_report_no_statistics(self, mock_campaign_data):
        """Test report generation with missing statistics."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Remove statistics from metadata
        reporter._load_metadata()
        reporter.metadata['statistics'] = {}

        # Re-save metadata
        with open(reporter.metadata_json, 'w') as f:
            json.dump(reporter.metadata, f)

        report_path = reporter.generate_report()

        assert os.path.exists(report_path)

        # Should handle missing statistics gracefully
        with open(report_path, 'r', encoding='utf-8') as f:
            html_content = f.read()

        assert 'No injection results available' in html_content

    def test_html_template_rendering(self, mock_campaign_data):
        """Test HTML template contains all required sections."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        report_path = reporter.generate_report()

        with open(report_path, 'r', encoding='utf-8') as f:
            html_content = f.read()

        # Check for required sections
        assert '<h2>Campaign Configuration</h2>' in html_content
        assert '<h2>Results Summary</h2>' in html_content
        assert '<h2>Top SDC-Causing Injections</h2>' in html_content

        # Check for metadata fields
        assert 'PRNG Seed' in html_content
        assert 'Fault Model' in html_content
        assert 'Total Injections' in html_content

        # Check for statistics
        assert 'DMR Effectiveness' in html_content

        # Check for chart
        assert 'outcomeChart' in html_content
        assert 'new Chart(' in html_content

    def test_html_template_css_styling(self, mock_campaign_data):
        """Test HTML template includes CSS styling."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        report_path = reporter.generate_report()

        with open(report_path, 'r', encoding='utf-8') as f:
            html_content = f.read()

        # Check for CSS styles
        assert '<style>' in html_content
        assert '</style>' in html_content
        assert 'font-family' in html_content
        assert '.stat-card' in html_content
        assert '.chart-container' in html_content

    def test_convenience_function(self, mock_campaign_data):
        """Test generate_report convenience function."""
        report_path = generate_report(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        assert os.path.exists(report_path)
        assert 'report.html' in report_path

    def test_report_with_no_dmr(self, mock_campaign_data):
        """Test report generation without DMR effectiveness."""
        reporter = CampaignReporter(
            campaign_id=mock_campaign_data['campaign_id'],
            results_dir=mock_campaign_data['results_dir']
        )

        # Remove DMR effectiveness from metadata
        reporter._load_metadata()
        reporter.metadata['statistics']['dmr_effectiveness'] = 0.0
        reporter.metadata['detection_string'] = None

        with open(reporter.metadata_json, 'w') as f:
            json.dump(reporter.metadata, f)

        report_path = reporter.generate_report()

        assert os.path.exists(report_path)

        # Verify DMR section not prominently displayed
        with open(report_path, 'r', encoding='utf-8') as f:
            html_content = f.read()

        # Should not show DMR effectiveness section when it's 0
        assert html_content.count('DMR Effectiveness') <= 1  # Only in table or not at all


class TestReportGeneration:
    """Integration tests for end-to-end report generation."""

    def test_full_report_generation_workflow(self, mock_campaign_data):
        """Test complete workflow from campaign data to HTML report."""
        campaign_id = mock_campaign_data['campaign_id']
        results_dir = mock_campaign_data['results_dir']

        # Generate report
        report_path = generate_report(campaign_id, results_dir)

        # Verify report exists
        assert os.path.exists(report_path)

        # Verify it's valid HTML
        with open(report_path, 'r', encoding='utf-8') as f:
            content = f.read()

        assert content.startswith('<!DOCTYPE html>')
        assert '</html>' in content

        # Verify all data is present
        assert campaign_id in content
        assert 'test_benchmark' in content
        assert '42' in content  # seed
        assert '10' in content  # total injections

    def test_report_file_location(self, mock_campaign_data):
        """Test report is saved in correct location."""
        campaign_id = mock_campaign_data['campaign_id']
        results_dir = mock_campaign_data['results_dir']

        report_path = generate_report(campaign_id, results_dir)

        expected_path = os.path.join(results_dir, campaign_id, 'report.html')
        assert report_path == expected_path
        assert os.path.exists(expected_path)
