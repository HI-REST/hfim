# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Results Reporter for FIM campaigns.

This module generates human-readable HTML reports from fault injection campaign
results. It uses Jinja2 templates for flexible report generation with
visualization of outcome distributions and detailed statistics.
"""

import csv
import json
import os

from fim.analysis.classifier import (EXTENDED_OUTCOMES, NON_SILICON_OUTCOMES,
                                     REPORT_OUTCOME_ORDER)
from fim.analysis.csv_io import ensure_injections_field_limit
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Any, Optional

try:
    from jinja2 import Template, Environment, BaseLoader
except ImportError:
    raise ImportError(
        "jinja2 is required for report generation. "
        "Install with: pip install jinja2"
    )

from fim.utils.logger import get_logger


# Constants
DEFAULT_RESULTS_DIR = "results"


class ReporterError(Exception):
    """Exception raised during report generation."""
    pass


class CampaignReporter:
    """
    Generates HTML reports from fault injection campaign results.

    The reporter loads campaign results from CSV and metadata JSON files,
    calculates statistics, and generates an HTML report with outcome
    visualization and detailed analysis.

    Attributes:
        campaign_id: Unique identifier for the campaign.
        results_dir: Directory containing campaign results.
        logger: Logger instance for reporting progress.
    """

    def __init__(self, campaign_id: str, results_dir: str = DEFAULT_RESULTS_DIR):
        """
        Initialize campaign reporter.

        Args:
            campaign_id: Campaign identifier (directory name in results/).
            results_dir: Base directory containing results (default: "results").

        Raises:
            ReporterError: If campaign results directory doesn't exist.
        """
        self.campaign_id = campaign_id
        self.results_dir = results_dir
        self.campaign_dir = os.path.join(results_dir, campaign_id)
        self.logger = get_logger(f"fim.reporter.{campaign_id}")

        # Validate campaign directory exists
        if not os.path.exists(self.campaign_dir):
            raise ReporterError(
                f"Campaign results not found: {self.campaign_dir}"
            )

        # Paths to campaign files
        self.injections_csv = os.path.join(self.campaign_dir, "injections.csv")
        self.metadata_json = os.path.join(self.campaign_dir, "metadata.json")
        self.report_html = os.path.join(self.campaign_dir, "report.html")

        # Data loaded from files
        self.metadata: Optional[Dict[str, Any]] = None
        self.injections: List[Dict[str, Any]] = []
        self.statistics: Optional[Dict[str, Any]] = None

    def generate_report(self) -> str:
        """
        Generate HTML report from campaign results.

        Returns:
            Path to generated HTML report file.

        Raises:
            ReporterError: If report generation fails.
        """
        self.logger.info("=" * 80)
        self.logger.info(f"GENERATING REPORT FOR CAMPAIGN: {self.campaign_id}")
        self.logger.info("=" * 80)

        try:
            # Load campaign data
            self._load_metadata()
            self._load_injections()

            # Extract statistics from metadata
            self.statistics = self.metadata.get('statistics', {})

            # Generate HTML report
            html_content = self._render_html()

            # Save report to file
            with open(self.report_html, 'w', encoding='utf-8') as f:
                f.write(html_content)

            self.logger.info(f"Report generated: {self.report_html}")
            self.logger.info("=" * 80)

            return self.report_html

        except Exception as e:
            raise ReporterError(f"Failed to generate report: {e}")

    def _load_metadata(self) -> None:
        """
        Load campaign metadata from JSON file.

        Raises:
            ReporterError: If metadata file doesn't exist or is invalid.
        """
        if not os.path.exists(self.metadata_json):
            raise ReporterError(f"Metadata file not found: {self.metadata_json}")

        try:
            with open(self.metadata_json, 'r') as f:
                self.metadata = json.load(f)
            self.logger.debug(f"Loaded metadata from: {self.metadata_json}")
        except json.JSONDecodeError as e:
            raise ReporterError(f"Invalid JSON in metadata file: {e}")
        except Exception as e:
            raise ReporterError(f"Failed to load metadata: {e}")

    def _load_injections(self) -> None:
        """
        Load injection results from CSV file.

        Raises:
            ReporterError: If CSV file doesn't exist or is invalid.
        """
        if not os.path.exists(self.injections_csv):
            raise ReporterError(f"Injections CSV not found: {self.injections_csv}")

        try:
            ensure_injections_field_limit()
            with open(self.injections_csv, 'r', newline='') as f:
                reader = csv.DictReader(f)
                self.injections = list(reader)
            self.logger.debug(f"Loaded {len(self.injections)} injections from CSV")
        except Exception as e:
            raise ReporterError(f"Failed to load injections CSV: {e}")

    def _get_top_sdc_injections(self, limit: int = 10) -> List[Dict[str, Any]]:
        """
        Get top injection points that caused SDC (Silent Data Corruption).

        Args:
            limit: Maximum number of injections to return.

        Returns:
            List of injection dictionaries with SDC outcomes.
        """
        sdc_injections = [
            inj for inj in self.injections
            if inj.get('outcome', '').lower() == 'sdc'
        ]

        # Sort by instruction count (earliest injections first)
        sdc_injections.sort(key=lambda x: int(x.get('instruction_count', 0)))

        return sdc_injections[:limit]

    def _get_outcome_data_for_chart(self) -> Dict[str, List]:
        """
        Prepare outcome data for pie chart visualization.

        The slices are the outcomes of the system under test, so they add up
        to valid_total and each has the percentage of its stat card.
        Framework rows (unknown, infrastructure_failure) are not a slice.

        Returns:
            Dictionary with labels, values, percentages and colors for the
            chart (all as lists).
        """
        # Outcome colors (matching standard severity levels)
        outcome_colors = {
            'masked': '#28a745',    # Green - good (fault had no effect)
            'detected': '#ffc107',  # Yellow - acceptable (detected by DMR)
            'sdc': '#dc3545',       # Red - critical (silent corruption)
            'crash': '#fd7e14',     # Orange - serious (system failure)
            'timeout': '#6c757d',   # Gray - inconclusive
        }
        # The target-specific outcomes, in shades of blue and violet.
        extended_colors = ['#17a2b8', '#007bff', '#6f42c1', '#6610f2', '#20c997',
                           '#0c5460', '#b19cd9']
        outcome_colors.update(zip(EXTENDED_OUTCOMES, extended_colors))

        labels: List[str] = []
        values: List[int] = []
        percentages: List[str] = []
        colors: List[str] = []

        # Order outcomes by criticality
        outcome_order = [o for o in REPORT_OUTCOME_ORDER if o not in NON_SILICON_OUTCOMES]
        outcome_order += EXTENDED_OUTCOMES

        for outcome in outcome_order:
            outcome_stats = self.statistics.get(outcome, {})
            count = outcome_stats.get('count', 0)
            if count > 0:  # Only include outcomes that occurred
                labels.append(outcome.upper())
                values.append(count)
                percentages.append(f"{outcome_stats.get('percentage', 0.0):.1f}")
                colors.append(outcome_colors.get(outcome, '#6c757d'))

        return {
            'labels': labels,
            'values': values,
            'percentages': percentages,
            'colors': colors,
        }

    def _get_extended_outcomes(self) -> List[Dict[str, Any]]:
        """The target-specific outcomes that occurred, for their stat cards."""
        return [{'label': o.replace('_', ' '), **self.statistics[o]}
                for o in EXTENDED_OUTCOMES
                if (self.statistics.get(o) or {}).get('count', 0) > 0]

    def _get_excluded_rows(self) -> Dict[str, int]:
        """The framework rows left out of the percentages, per outcome."""
        return {o: self.statistics[o]['count'] for o in sorted(NON_SILICON_OUTCOMES)
                if (self.statistics.get(o) or {}).get('count', 0) > 0}

    def _render_html(self) -> str:
        """
        Render HTML report using Jinja2 template.

        Returns:
            HTML content as string.
        """
        template_str = self._get_html_template()
        template = Template(template_str)

        # Prepare data for template
        chart_data = self._get_outcome_data_for_chart()
        top_sdc = self._get_top_sdc_injections(limit=10)

        # Calculate derived metrics
        total = self.statistics.get('total', 0)
        dmr_effectiveness = self.statistics.get('dmr_effectiveness', 0.0)

        # Format timestamps
        report_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        campaign_completed = self.metadata.get('completed_at', 'Unknown')

        # Convert statistics to JSON-serializable dict
        # (Sometimes stats contain dict_values objects that aren't JSON serializable)
        stats_dict = {}
        for key, value in self.statistics.items():
            if isinstance(value, dict):
                stats_dict[key] = dict(value)
            else:
                stats_dict[key] = value

        # Pre-serialize chart data as JSON strings for JavaScript
        import json
        chart_labels_json = json.dumps(chart_data['labels'])
        chart_values_json = json.dumps(chart_data['values'])
        chart_percentages_json = json.dumps(chart_data['percentages'])
        chart_colors_json = json.dumps(chart_data['colors'])

        # Render template
        html = template.render(
            campaign_id=self.campaign_id,
            benchmark=self.metadata.get('benchmark', 'Unknown'),
            seed=self.metadata.get('seed', 0),
            fault_model=self.metadata.get('fault_model', 'Unknown'),
            total_injections=total,
            detection_string=self.metadata.get('detection_string', 'None'),
            config_path=self.metadata.get('config_path', 'Unknown'),
            target_types=', '.join(self.metadata.get('target_types', [])),
            completed_at=campaign_completed,
            report_timestamp=report_timestamp,
            statistics=stats_dict,
            chart_labels_json=chart_labels_json,
            chart_values_json=chart_values_json,
            chart_percentages_json=chart_percentages_json,
            chart_colors_json=chart_colors_json,
            extended_outcomes=self._get_extended_outcomes(),
            excluded_rows=self._get_excluded_rows(),
            top_sdc=top_sdc,
            dmr_effectiveness=dmr_effectiveness,
            rescaled=self._rescaled(),
        )

        return html

    def _rescaled(self) -> Optional[Dict[str, Any]]:
        """An RTL draw that pruned targets: the rates over every chosen
        bit, from metadata.json (statistics_rescaled) or, for a campaign
        written before it, from its rtl_targets.json (rtl_report); None for
        any other campaign, whose report then does not change."""
        rescaled = (self.metadata or {}).get('statistics_rescaled')
        if isinstance(rescaled, dict) and rescaled.get('outcomes'):
            return rescaled
        from fim.analysis.rtl_report import counts_of, rescaled_rates
        try:
            return rescaled_rates(self.campaign_dir, counts_of(self.statistics or {}))
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _get_html_template(self) -> str:
        """
        Get HTML template string for report generation.

        Returns:
            HTML template with Jinja2 placeholders.
        """
        return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>FIM Campaign Report - {{ campaign_id }}</title>
    <style>
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
            line-height: 1.6;
            color: #333;
            background: #f5f5f5;
            padding: 20px;
        }
        .container {
            max-width: 1200px;
            margin: 0 auto;
            background: white;
            padding: 30px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }
        header {
            border-bottom: 3px solid #007bff;
            padding-bottom: 20px;
            margin-bottom: 30px;
        }
        h1 {
            color: #007bff;
            font-size: 2.5em;
            margin-bottom: 10px;
        }
        h2 {
            color: #495057;
            font-size: 1.8em;
            margin-top: 30px;
            margin-bottom: 15px;
            border-bottom: 2px solid #e9ecef;
            padding-bottom: 10px;
        }
        h3 {
            color: #6c757d;
            font-size: 1.3em;
            margin-top: 20px;
            margin-bottom: 10px;
        }
        .meta-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
            gap: 15px;
            margin-bottom: 30px;
        }
        .meta-item {
            background: #f8f9fa;
            padding: 15px;
            border-radius: 5px;
            border-left: 4px solid #007bff;
        }
        .meta-label {
            font-weight: bold;
            color: #6c757d;
            font-size: 0.9em;
            text-transform: uppercase;
            margin-bottom: 5px;
        }
        .meta-value {
            color: #212529;
            font-size: 1.1em;
        }
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 15px;
            margin-bottom: 30px;
        }
        .stat-card {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 20px;
            border-radius: 8px;
            text-align: center;
            box-shadow: 0 4px 6px rgba(0,0,0,0.1);
        }
        .stat-card.masked { background: linear-gradient(135deg, #28a745 0%, #20c997 100%); }
        .stat-card.detected { background: linear-gradient(135deg, #ffc107 0%, #ff9800 100%); }
        .stat-card.sdc { background: linear-gradient(135deg, #dc3545 0%, #c82333 100%); }
        .stat-card.crash { background: linear-gradient(135deg, #fd7e14 0%, #e83e8c 100%); }
        .stat-card.timeout { background: linear-gradient(135deg, #6c757d 0%, #495057 100%); }
        .stat-value {
            font-size: 2.5em;
            font-weight: bold;
            margin-bottom: 5px;
        }
        .stat-label {
            font-size: 0.9em;
            opacity: 0.9;
            text-transform: uppercase;
        }
        .stat-percentage {
            font-size: 1.1em;
            margin-top: 5px;
        }
        .chart-container {
            margin: 30px 0;
            text-align: center;
        }
        .chart-wrapper {
            display: inline-block;
            max-width: 600px;
            width: 100%;
        }
        canvas {
            max-width: 100%;
            height: auto;
        }
        table {
            width: 100%;
            border-collapse: collapse;
            margin-top: 15px;
            font-size: 0.9em;
        }
        th, td {
            text-align: left;
            padding: 12px;
            border-bottom: 1px solid #dee2e6;
        }
        th {
            background: #f8f9fa;
            font-weight: bold;
            color: #495057;
            text-transform: uppercase;
            font-size: 0.85em;
        }
        tr:hover {
            background: #f8f9fa;
        }
        .outcome-badge {
            display: inline-block;
            padding: 4px 8px;
            border-radius: 3px;
            font-size: 0.85em;
            font-weight: bold;
            text-transform: uppercase;
        }
        .outcome-sdc { background: #dc3545; color: white; }
        .outcome-crash { background: #fd7e14; color: white; }
        .outcome-detected { background: #ffc107; color: #212529; }
        .outcome-masked { background: #28a745; color: white; }
        .outcome-timeout { background: #6c757d; color: white; }
        .dmr-effectiveness {
            background: linear-gradient(135deg, #17a2b8 0%, #138496 100%);
            color: white;
            padding: 25px;
            border-radius: 8px;
            text-align: center;
            margin: 20px 0;
        }
        .dmr-value {
            font-size: 3em;
            font-weight: bold;
        }
        .dmr-label {
            font-size: 1.2em;
            margin-top: 10px;
        }
        .no-data {
            text-align: center;
            color: #6c757d;
            padding: 40px;
            background: #f8f9fa;
            border-radius: 5px;
        }
        footer {
            margin-top: 50px;
            padding-top: 20px;
            border-top: 2px solid #e9ecef;
            text-align: center;
            color: #6c757d;
            font-size: 0.9em;
        }
        .code {
            font-family: 'Courier New', monospace;
            background: #f8f9fa;
            padding: 2px 6px;
            border-radius: 3px;
            font-size: 0.9em;
        }
    </style>
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
</head>
<body>
    <div class="container">
        <header>
            <h1>Fault Injection Campaign Report</h1>
            <p style="color: #6c757d; font-size: 1.1em; margin-top: 10px;">
                Campaign ID: <span class="code">{{ campaign_id }}</span>
            </p>
        </header>

        <section>
            <h2>Campaign Configuration</h2>
            <div class="meta-grid">
                <div class="meta-item">
                    <div class="meta-label">Benchmark</div>
                    <div class="meta-value">{{ benchmark }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Fault Model</div>
                    <div class="meta-value">{{ fault_model }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">PRNG Seed</div>
                    <div class="meta-value">{{ seed }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Total Injections</div>
                    <div class="meta-value">{{ total_injections }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Target Types</div>
                    <div class="meta-value">{{ target_types }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Detection String</div>
                    <div class="meta-value">{{ detection_string if detection_string else 'None' }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Completed At</div>
                    <div class="meta-value">{{ completed_at }}</div>
                </div>
                <div class="meta-item">
                    <div class="meta-label">Config File</div>
                    <div class="meta-value code" style="font-size: 0.85em; word-break: break-all;">{{ config_path }}</div>
                </div>
            </div>
        </section>

        <section>
            <h2>Results Summary</h2>

            {% if statistics and statistics.total > 0 %}{% if rescaled %}
            <p>Percentages over the drawn subset: {{ rescaled.bits }} of {{ rescaled.chosen_bits }} bits. The {{ rescaled.pruned_bits }} pruned bits are masked by construction; "of all bits" is the rate over all {{ rescaled.chosen_bits }} chosen bits (exact rescaling). Failure (every outcome but masked): {{ "%.1f"|format(100 * rescaled.outcomes.failure.drawn.estimate) }}% of the drawn subset, {{ "%.1f"|format(100 * rescaled.outcomes.failure.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.failure.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.failure.rescaled.upper) }}%], Wilson {{ "%.0f"|format(100 * rescaled.confidence) }}%. Compare campaigns with different pruning by the rate of all bits.{% for name, label in [("sdc", "SDC"), ("crash", "crash"), ("timeout", "timeout"), ("detected", "detected"), ("failure", "failure")] if rescaled.outcomes[name].rule_of_three %}{% if loop.first %} Upper bounds over all bits of the outcomes that never happened (rule of three):{% endif %} {{ label }} {{ "%.2f"|format(100 * rescaled.outcomes[name].rule_of_three.rescaled) }}%{{ "," if not loop.last else "." }}{% endfor %}</p>{% endif %}

            <div class="stats-grid">
                {% if statistics.masked.count > 0 %}
                <div class="stat-card masked">
                    <div class="stat-value">{{ statistics.masked.count }}</div>
                    <div class="stat-label">Masked</div>
                    <div class="stat-percentage">{{ "%.1f"|format(statistics.masked.percentage) }}%</div>{% if rescaled %}<div class="stat-percentage" style="font-size: 0.85em;">{{ "%.1f"|format(100 * rescaled.outcomes.masked.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.masked.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.masked.rescaled.upper) }}%]</div>{% endif %}
                </div>
                {% endif %}

                {% if statistics.detected.count > 0 %}
                <div class="stat-card detected">
                    <div class="stat-value">{{ statistics.detected.count }}</div>
                    <div class="stat-label">Detected</div>
                    <div class="stat-percentage">{{ "%.1f"|format(statistics.detected.percentage) }}%</div>{% if rescaled %}<div class="stat-percentage" style="font-size: 0.85em;">{{ "%.1f"|format(100 * rescaled.outcomes.detected.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.detected.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.detected.rescaled.upper) }}%]</div>{% endif %}
                </div>
                {% endif %}

                {% if statistics.sdc.count > 0 %}
                <div class="stat-card sdc">
                    <div class="stat-value">{{ statistics.sdc.count }}</div>
                    <div class="stat-label">SDC</div>
                    <div class="stat-percentage">{{ "%.1f"|format(statistics.sdc.percentage) }}%</div>{% if rescaled %}<div class="stat-percentage" style="font-size: 0.85em;">{{ "%.1f"|format(100 * rescaled.outcomes.sdc.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.sdc.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.sdc.rescaled.upper) }}%]</div>{% endif %}
                </div>
                {% endif %}

                {% if statistics.crash.count > 0 %}
                <div class="stat-card crash">
                    <div class="stat-value">{{ statistics.crash.count }}</div>
                    <div class="stat-label">Crash</div>
                    <div class="stat-percentage">{{ "%.1f"|format(statistics.crash.percentage) }}%</div>{% if rescaled %}<div class="stat-percentage" style="font-size: 0.85em;">{{ "%.1f"|format(100 * rescaled.outcomes.crash.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.crash.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.crash.rescaled.upper) }}%]</div>{% endif %}
                </div>
                {% endif %}

                {% if statistics.timeout.count > 0 %}
                <div class="stat-card timeout">
                    <div class="stat-value">{{ statistics.timeout.count }}</div>
                    <div class="stat-label">Timeout</div>
                    <div class="stat-percentage">{{ "%.1f"|format(statistics.timeout.percentage) }}%</div>{% if rescaled %}<div class="stat-percentage" style="font-size: 0.85em;">{{ "%.1f"|format(100 * rescaled.outcomes.timeout.rescaled.estimate) }}% of all bits [{{ "%.1f"|format(100 * rescaled.outcomes.timeout.rescaled.lower) }}%, {{ "%.1f"|format(100 * rescaled.outcomes.timeout.rescaled.upper) }}%]</div>{% endif %}
                </div>
                {% endif %}

                {% for o in extended_outcomes %}
                <div class="stat-card">
                    <div class="stat-value">{{ o.count }}</div>
                    <div class="stat-label">{{ o.label }}</div>
                    <div class="stat-percentage">{{ "%.1f"|format(o.percentage) }}%</div>
                </div>
                {% endfor %}
            </div>

            {% if excluded_rows %}
            <p>Not in the percentages or the chart, because they say nothing about the system under test:{% for name, count in excluded_rows.items() %} {{ count }} {{ name }}{{ "," if not loop.last else "." }}{% endfor %}</p>
            {% endif %}

            {% if dmr_effectiveness > 0 %}
            <div class="dmr-effectiveness">
                <div class="dmr-value">{{ "%.1f"|format(dmr_effectiveness) }}%</div>
                <div class="dmr-label">DMR Effectiveness</div>
                <div style="margin-top: 10px; opacity: 0.9; font-size: 0.9em;">
                    Fault detection rate: DETECTED / (DETECTED + SDC + CRASH)
                </div>
            </div>
            {% endif %}

            <div class="chart-container">
                <h3>Outcome Distribution{% if rescaled %} (drawn subset: {{ rescaled.bits }} of {{ rescaled.chosen_bits }} bits){% endif %}</h3>
                <div class="chart-wrapper">
                    <canvas id="outcomeChart"></canvas>
                </div>
            </div>

            {% else %}
            <div class="no-data">No injection results available</div>
            {% endif %}
        </section>

        {% if top_sdc %}
        <section>
            <h2>Top SDC-Causing Injections</h2>
            <p style="color: #6c757d; margin-bottom: 15px;">
                Silent Data Corruption (SDC) injections that produced incorrect output without detection:
            </p>
            <table>
                <thead>
                    <tr>
                        <th>ID</th>
                        <th>Instruction</th>
                        <th>Target</th>
                        <th>Target Name</th>
                        <th>Original Value</th>
                        <th>Faulty Value</th>
                        <th>Bit Position</th>
                        <th>State Match</th>
                    </tr>
                </thead>
                <tbody>
                    {% for inj in top_sdc %}
                    <tr>
                        <td>{{ inj.injection_id }}</td>
                        <td>{{ inj.instruction_count }}</td>
                        <td>{{ inj.target_type }}</td>
                        <td class="code">{{ inj.target_name }}</td>
                        <td class="code">{{ inj.original_value }}</td>
                        <td class="code">{{ inj.faulty_value }}</td>
                        <td>{{ inj.bit_position }}</td>
                        <td>{{ {'true': 'Yes', 'false': 'No'}.get(inj.state_match|string|lower, '-') }}</td>
                    </tr>
                    {% endfor %}
                </tbody>
            </table>
        </section>
        {% endif %}

        <footer>
            <p>Generated by FIM (Fault Injection Manager) on {{ report_timestamp }}</p>
            <p style="margin-top: 5px;">RISC-V C906 QEMU Simulation Framework</p>
        </footer>
    </div>

    <script>
        // Render pie chart for outcome distribution
        {% if statistics and statistics.total > 0 %}
        const ctx = document.getElementById('outcomeChart').getContext('2d');
        const chartLabels = {{ chart_labels_json | safe }};
        const chartValues = {{ chart_values_json | safe }};
        const chartPercentages = {{ chart_percentages_json | safe }};
        const chartColors = {{ chart_colors_json | safe }};

        new Chart(ctx, {
            type: 'pie',
            data: {
                labels: chartLabels,
                datasets: [{
                    data: chartValues,
                    backgroundColor: chartColors,
                    borderWidth: 2,
                    borderColor: '#fff'
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: true,
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: {
                            padding: 15,
                            font: {
                                size: 14
                            }
                        }
                    },
                    tooltip: {
                        callbacks: {
                            label: function(context) {
                                const label = context.label || '';
                                const value = context.parsed || 0;
                                return label + ': ' + value + ' (' + chartPercentages[context.dataIndex] + '%)';
                            }
                        }
                    }
                }
            }
        });
        {% endif %}
    </script>
</body>
</html>
"""


def generate_report(campaign_id: str, results_dir: str = DEFAULT_RESULTS_DIR) -> str:
    """
    Convenience function to generate report for a campaign.

    Args:
        campaign_id: Campaign identifier (directory name in results/).
        results_dir: Base directory containing results (default: "results").

    Returns:
        Path to generated HTML report file.

    Raises:
        ReporterError: If report generation fails.

    Example:
        >>> report_path = generate_report("quicksort_dmr_20260203_143022_123456")
        >>> print(f"Report: {report_path}")
        Report: results/quicksort_dmr_20260203_143022_123456/report.html
    """
    reporter = CampaignReporter(campaign_id, results_dir)
    return reporter.generate_report()
