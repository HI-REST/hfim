# fim/core/ - local rules

This directory holds the simulator backends and the shared fault primitives. **Most fragile code in the project lives here.** Read before editing.

## File map

| File | Role | Edit policy |
|---|---|---|
| `simulator_controller.py` | The abstract base both backends implement | Edit only via an agreed interface change. Adding methods is fine; changing signatures of existing methods breaks parity. |
| `qemu_controller.py` | QEMU backend (production) | **Do not edit during gem5 work unless the change requires it.** Any edit must keep `pytest tests/test_backend_parity.py::test_qemu_unchanged` green. |
| `qemu_simulator.py` | Thin adapter over qemu_controller | Same policy as qemu_controller.py. |
| `gem5_controller.py` | gem5 backend | Active work area. Must use only abstractions from `simulator_controller.py`; no QEMU imports. |
| `gem5_simulator.py` | Thin adapter over gem5_controller | Active work area. |
| `gdb_controller.py` | GDB/MI protocol - used by QEMU backend | Edit only for QEMU bug fixes. Not used by gem5. |
| `fault_models.py` | **THE SHARED FAULT MATH.** Both backends call into this. | Adding new fault models is fine. Changing existing `inject()` semantics breaks all reproducibility. If you must, bump a version constant and migrate callers. |
| `checkpoint.py` | QEMU savevm/loadvm wrapper | QEMU-specific; gem5 has its own checkpoint mechanism via `m5.checkpoint()`. |
| `fim.py` | Top-level orchestration | Backend-agnostic. Must dispatch via `simulator_controller`, never reference QEMU or gem5 directly. |

## Rules

1. **Backend isolation**: `qemu_*.py` never imports `gem5_*.py` and vice versa. Cross-imports are a parity violation.
2. **No backend-specific bit math**: `^=`, `& ~mask`, `| mask` on user-supplied bit positions belongs in `fault_models.py`. If you see it elsewhere, that's a bug.
3. **Lazy gem5 imports**: `base_campaign.py` imports `gem5_simulator` only when `simulator_backend: gem5` is selected. QEMU-only users must not need gem5 installed.
4. **No `# type: ignore` to silence parity test failures.** If a parity test fails, fix the test or fix the code - never silence it.

## How to add a new fault target (cache, memory, dram, …)

1. Describe the target and how to verify it in an extension proposal.
2. Add an enum value to whatever target enum exists in `fault_models.py`.
3. Implement the target read/write in *both* `qemu_controller.py` and `gem5_controller.py` - or, if a backend can't support it (e.g., QEMU can't see cache), implement a clean reject path with a clear error.
4. Add a test for the supported behavior or the rejection on each backend.
5. Run the parity test suite.

## When in doubt

The offline suite and the live QEMU comparison cover different cases. Follow the [live verification instructions](../../AGENTS.md#live-qemu-verification) for changes affecting QEMU results.
