# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM Campaign Management.

Campaign classes for orchestrating fault injection experiments.
"""

from fim.campaigns.base_campaign import (
    BaseCampaign,
    InjectionResult,
    CampaignError,
    CampaignSetupError,
    CampaignExecutionError,
)
from fim.campaigns.register_campaign import RegisterCampaign
from fim.campaigns.memory_campaign import MemoryCampaign

__all__ = [
    "BaseCampaign",
    "InjectionResult",
    "CampaignError",
    "CampaignSetupError",
    "CampaignExecutionError",
    "RegisterCampaign",
    "MemoryCampaign",
]
