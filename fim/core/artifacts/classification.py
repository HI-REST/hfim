# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Classification: every campaign setting, every Board Description
property and every hfim.yaml key belongs to exactly one group.

The group decides which Record a change reaches:

  program          the Build Record (and through it every later Artifact)
  build_output     a path to a Build file. The Golden fingerprints the file
                   content, never the path
  execution_setup  the Golden Record
  checkpoint       the Checkpoint Record only (Checkpoint Setting)
  injection_plan   the Campaign Result only
  neutral          no Record. Provenance lists it for the reader

A setting outside the table counts as execution_setup at run time, so an
unclassified key measures the Golden again rather than hiding a change.
tests/artifacts/test_classification.py fails on any setting the
loader accepts, or board property the core reads, that has no entry.
"""
from typing import Dict, Iterable, List

# The tables are projections of the Key Schema: a key's
# group is declared once, on its Setting, Board Property or template key.
from fim.core.configuration import schema as _schema
from fim.core.configuration.schema import Group

CONFIG_CLASSIFICATION: Dict[str, Group] = _schema.CONFIG_CLASSIFICATION

# Settings whose value is a path. Their content enters a Record through a
# port (Build outputs, Simulator Install, Board Description, the faultlist),
# never the path string, so the Record Key does not depend on where the
# repository or the install lives.
PATH_SETTINGS = _schema.PATH_SETTINGS
# Settings naming a configuration file the run reads: by content when it
# exists (staleness._golden).
CONTENT_FILE_SETTINGS = _schema.CONTENT_FILE_SETTINGS
CONTENT_FILE_ENABLED_BY = _schema.CONTENT_FILE_ENABLED_BY

# Board Description properties, by dotted path, that hfim reads
# (fim/utils/board.py). Descriptive sections the core does not read are
# Neutral as a whole (BOARD_NEUTRAL_SECTIONS).
BOARD_CLASSIFICATION: Dict[str, Group] = dict(_schema.BOARD_CLASSIFICATION)
BOARD_NEUTRAL_SECTIONS = _schema.BOARD_NEUTRAL_SECTIONS
# Sections the core reads as a whole, property by name, in code that
# validates them itself (their properties count as Execution Setup).
BOARD_READ_SECTIONS = _schema.BOARD_READ_SECTIONS
# What a board.yaml may say that the core does not read.
BOARD_DESCRIPTIVE_SECTIONS = _schema.BOARD_DESCRIPTIVE_SECTIONS
BOARD_DESCRIPTIVE = _schema.BOARD_DESCRIPTIVE


def board_property_known(prop: str) -> bool:
    """Whether a board.yaml property (section.key) is read by the core or
    declared descriptive. Anything else is read by nothing."""
    section = prop.split(".", 1)[0]
    return (prop in BOARD_CLASSIFICATION or prop in BOARD_DESCRIPTIVE
            or section in BOARD_NEUTRAL_SECTIONS or section in BOARD_READ_SECTIONS
            or section in BOARD_DESCRIPTIVE_SECTIONS)


# hfim.yaml keys. `toolchain` and `build` decide the Build. The others
# describe the template or point to files whose content enters elsewhere.
TEMPLATE_CLASSIFICATION: Dict[str, Group] = dict(_schema.TEMPLATE_CLASSIFICATION)

_SCOPES = {
    "config": CONFIG_CLASSIFICATION,
    "board": BOARD_CLASSIFICATION,
    "template": TEMPLATE_CLASSIFICATION,
}


def _annotation(key: str) -> bool:
    # An `x_` key is a note for people: Neutral.
    return key.split(".")[-1].startswith(_schema.ANNOTATION_PREFIX)


def classify(key: str, scope: str = "config") -> Group:
    """The group of `key`. An unclassified key is execution_setup."""
    if scope == "board" and key.split(".", 1)[0] in BOARD_NEUTRAL_SECTIONS:
        return Group.NEUTRAL
    if _annotation(key):
        return Group.NEUTRAL
    return _SCOPES[scope].get(key, Group.EXECUTION_SETUP)


def is_classified(key: str, scope: str = "config") -> bool:
    if scope == "board" and key.split(".", 1)[0] in BOARD_NEUTRAL_SECTIONS:
        return True
    return key in _SCOPES[scope] or _annotation(key)


def unclassified(keys: Iterable[str], scope: str = "config") -> List[str]:
    return sorted(k for k in set(keys) if not is_classified(k, scope))


def keys_in(group: Group, scope: str = "config") -> List[str]:
    return sorted(k for k, g in _SCOPES[scope].items() if g is group)
