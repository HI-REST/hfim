#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
Generate Report Script for FIM.

This script generates HTML reports from completed fault injection campaigns.
It loads campaign results from CSV and metadata files, then produces an HTML
report with outcome statistics and visualizations.

Usage:
    python3 generate_report.py <campaign_id>
    python3 generate_report.py quicksort_dmr_20260203_143022_123456

The campaign_id should match a directory name in the results/ folder.
"""

import argparse
import logging
import sys
from pathlib import Path

# Add FIM package to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fim.analysis import generate_report, ReporterError
from fim.utils import get_logger, initialize_logging


def main():
    """Main entry point for report generation script."""
    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="Generate HTML report from FIM campaign results",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s quicksort_dmr_20260203_143022_123456
  %(prog)s --results-dir /path/to/results my_campaign_id
  %(prog)s --log-level DEBUG campaign_id
        """
    )
    parser.add_argument(
        'campaign_id',
        help='Campaign identifier (directory name in results/)'
    )
    parser.add_argument(
        '--results-dir',
        default='results',
        help='Base directory containing campaign results (default: results)'
    )
    parser.add_argument(
        '--log-level',
        default='INFO',
        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR'],
        help='Set logging level (default: INFO)'
    )
    parser.add_argument(
        '-v', '--verbose',
        action='store_true',
        help='Enable verbose output (same as --log-level DEBUG)'
    )

    args = parser.parse_args()

    # Set log level (convert string to logging constant)
    log_level_str = 'DEBUG' if args.verbose else args.log_level
    log_level = getattr(logging, log_level_str)

    # Initialize logging
    initialize_logging(level=log_level)
    logger = get_logger("fim.scripts.generate_report")

    try:
        # Generate report
        logger.info(f"Generating report for campaign: {args.campaign_id}")
        report_path = generate_report(
            campaign_id=args.campaign_id,
            results_dir=args.results_dir
        )

        # Success message
        print("")
        print("=" * 80)
        print("REPORT GENERATED SUCCESSFULLY")
        print("=" * 80)
        print(f"Campaign ID: {args.campaign_id}")
        print(f"Report file: {report_path}")
        print("")
        print("Open the report in your browser:")
        print(f"  file://{Path(report_path).absolute()}")
        print("=" * 80)

        return 0

    except ReporterError as e:
        logger.error(f"Report generation failed: {e}")
        return 1
    except KeyboardInterrupt:
        logger.warning("Report generation interrupted by user")
        return 130
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
