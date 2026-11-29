# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM utilities package.

This package provides utility classes and functions for the Fault Injection Manager.
"""

from fim.utils.prng import SeededPRNG
from fim.utils.logger import (
    FIMLogger,
    get_logger,
    set_log_level,
    initialize_logging,
)
from fim.utils.elf_parser import (
    ELFParser,
    ELFParserError,
    ELFFileNotFoundError,
    ELFSymbolNotFoundError,
    ELFSectionNotFoundError,
    ELFVariableNotFoundError,
    ELFNoDWARFInfoError,
)
from fim.utils.config import (
    load_config,
    validate_config,
    apply_defaults,
    ConfigError,
    ConfigValidationError,
    ConfigFileNotFoundError,
)
from fim.utils.injection_file_writer import (
    InjectionFileWriter,
    InjectionFileWriterError,
)
from fim.utils.provenance import (
    CampaignProvenance,
    ProvenanceError,
)
from fim.utils.elf_provenance import (
    read_elf_provenance,
    format_provenance as format_elf_provenance,
    verify_provenance_matches,
)

__all__ = [
    "SeededPRNG",
    "FIMLogger",
    "get_logger",
    "set_log_level",
    "initialize_logging",
    "ELFParser",
    "ELFParserError",
    "ELFFileNotFoundError",
    "ELFSymbolNotFoundError",
    "ELFSectionNotFoundError",
    "ELFVariableNotFoundError",
    "ELFNoDWARFInfoError",
    "load_config",
    "validate_config",
    "apply_defaults",
    "ConfigError",
    "ConfigValidationError",
    "ConfigFileNotFoundError",
    "InjectionFileWriter",
    "InjectionFileWriterError",
    "CampaignProvenance",
    "ProvenanceError",
    "read_elf_provenance",
    "format_elf_provenance",
    "verify_provenance_matches",
]
