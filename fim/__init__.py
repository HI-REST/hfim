# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM - Fault Injection Manager.

A comprehensive fault injection framework for RISC-V C906 QEMU simulation.
"""

# The main controller is loaded lazily so that importing a lightweight
# subpackage (one that runs as a different OS user) does not drag in the whole core chain -- that chain opens the
# shared logs/fim.log at import time and dies with PermissionError when
# the importing user does not own the FIM tree.
__version__ = "1.16.2"

DOCS_URL = f"https://github.com/HI-REST/hfim/blob/v{__version__}/docs"

_LAZY = {
    "FIM": "fim.core.fim",
    "FIMError": "fim.core.fim",
    "FIMConfigError": "fim.core.fim",
    "FIMExecutionError": "fim.core.fim",
    "create_fim": "fim.core.fim",
}


def __getattr__(name):
    module_path = _LAZY.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    module = importlib.import_module(module_path)
    return getattr(module, name)

__all__ = [
    "FIM",
    "FIMError",
    "FIMConfigError",
    "FIMExecutionError",
    "create_fim",
]
