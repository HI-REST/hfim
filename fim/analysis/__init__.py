# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM analysis package.

This package provides tools for analyzing fault injection campaign results:
- Outcome classification (FAIL* methodology)
- Golden run comparison
- Result reporting and visualization
"""

from fim.analysis.classifier import OutcomeClassifier, Outcome, ClassifierError
from fim.analysis.comparator import (
    GoldenComparator,
    StateComparator,
    ComparatorError,
    GoldenDataNotFoundError,
    StateComparisonError,
    DivergencePoint,
    OutputDifference
)
from fim.analysis.reporter import CampaignReporter, ReporterError, generate_report
from fim.analysis.observable_state import (
    ObservableState,
    VariableValue,
    MemoryRegion,
    StateDifference,
    ObservableStateError,
    StateCaptureError
)

__all__ = [
    'OutcomeClassifier',
    'Outcome',
    'ClassifierError',
    'GoldenComparator',
    'StateComparator',
    'ComparatorError',
    'GoldenDataNotFoundError',
    'StateComparisonError',
    'DivergencePoint',
    'OutputDifference',
    'CampaignReporter',
    'ReporterError',
    'generate_report',
    'ObservableState',
    'VariableValue',
    'MemoryRegion',
    'StateDifference',
    'ObservableStateError',
    'StateCaptureError',
]
