# fim/campaigns/ - local rules

Backend-agnostic campaign logic. Code here must work for *both* backends through the `SimulatorController` interface.

## Files

| File | Role |
|---|---|
| `base_campaign.py` | Backend dispatcher. `simulator_backend` YAML key → controller. **Default backend is qemu.** |
| `register_campaign.py` | Register-target campaigns. |
| `cache_campaign.py` | Cache-target campaigns (gem5 only). |
| `memory_campaign.py` | Memory-target campaigns. |
| `parallel_runner.py` | Parallel campaign orchestration (works with any backend). |
| `gem5_parallel_runner.py` | gem5-specific parallel runner (subprocess-per-injection). |

## Hard rules

1. **Never import `QEMUController` or `Gem5Controller` directly from a campaign**. Always go through `self._create_simulator_controller()`.
2. **The dispatcher logic in `base_campaign.py:_create_simulator_controller()` is parity-critical.** Changes here must:
   - Keep `default → qemu` semantics intact
   - Keep gem5 imports lazy
   - Raise `CampaignSetupError` (not a generic Exception) on unknown backend
3. **Unknown YAML keys must be rejected**, not silently ignored. Use the schema validation in `fim/utils/config.py`.

The offline dispatch and schema checks live in [test_backend_parity.py](../../tests/test_backend_parity.py). For the live comparison, follow the [QEMU verification instructions](../../AGENTS.md#live-qemu-verification).
