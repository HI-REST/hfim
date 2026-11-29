# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
CsrCampaign: control-and-status-register faults.

Only the OVP backend injects into a CSR, and only from an explicit
faultlist (faultlist_csv): there is no seeded draw over CSRs.
The replay loop of the OVP backend dispatches every row itself, as the gem5
loop does for cache rows; this class only carries the campaign.
"""
from typing import Optional, Tuple

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, CampaignSetupError
from fim.core.fault_models import FaultModel


class CsrCampaign(BaseCampaign):
    """A campaign whose faults are CSR rows of an explicit faultlist."""

    def _select_injection_target(self) -> Tuple[str, str]:
        raise CampaignSetupError(
            "CSR faults are replayed from an explicit faultlist (faultlist_csv) on the "
            "OVP backend; there is no seeded draw over CSRs")

    def inject_fault(
        self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None
    ) -> Tuple[int, int, int]:
        raise CampaignExecutionError(
            "CSR faults run only on the OVP backend, whose replay loop injects them "
            "(simulator_backend: ovp)")
