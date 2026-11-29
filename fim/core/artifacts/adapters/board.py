# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""BoardDescription over the template's board.yaml (fim.utils.board).

Every property under a section becomes one dotted entry (cpu.clusters,
emulation.exit_device), so a verdict names the property that changed and
classification.py decides, property by property, which Record it reaches.
"""
from pathlib import Path
from typing import Any, Dict, Mapping

from ..inputs import LoadedCampaign


class BoardYaml:
    def properties(self, lc: LoadedCampaign) -> Mapping[str, Any]:
        import yaml
        from fim.core.configuration.sources import read_yaml
        spec = lc.campaign.board_spec
        if not spec or not Path(str(spec)).is_file():
            return {}
        # Read every time, not through the cached sources.read_board: an
        # edited board.yaml must reach the next plan in the same process.
        try:
            data = read_yaml(str(spec)) or {}
        except (OSError, yaml.YAMLError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Any] = {}
        for section, body in data.items():
            if isinstance(body, dict):
                for key, value in body.items():
                    out[f"{section}.{key}"] = value
            else:
                out[str(section)] = body
        return out
