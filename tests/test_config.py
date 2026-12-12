# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for campaign configuration loading and validation.
"""

import os
import tempfile
from pathlib import Path
import pytest
import yaml

from fim.utils.config import (
    load_config,
    validate_config,
    apply_defaults,
    ConfigError,
    ConfigValidationError,
    ConfigFileNotFoundError,
    REQUIRED_FIELDS,
    DEFAULTS,
)


# Minimal valid configuration
MINIMAL_CONFIG = {
    "benchmark": "test_benchmark",
    "seed": 42,
    "num_injections": 100,
    "target_types": ["register"],
    "target_registers": ["x10", "x11"],
    "fault_model": "single_bit_flip",
    "timeout": 30,
}


class TestConfigLoading:
    """Test configuration file loading."""

    def test_load_valid_config(self, tmp_path):
        """Test loading a valid configuration file."""
        config_file = tmp_path / "test_config.yaml"
        with open(config_file, 'w') as f:
            yaml.dump(MINIMAL_CONFIG, f)

        config = load_config(str(config_file))
        assert config["benchmark"] == "test_benchmark"
        assert config["seed"] == 42
        assert config["num_injections"] == 100

    def test_load_nonexistent_file(self):
        """Test loading a non-existent configuration file."""
        with pytest.raises(ConfigFileNotFoundError):
            load_config("/nonexistent/config.yaml")

    def test_load_empty_file(self, tmp_path):
        """Test loading an empty configuration file."""
        config_file = tmp_path / "empty.yaml"
        config_file.write_text("")

        with pytest.raises(ConfigError, match="empty"):
            load_config(str(config_file))

    def test_load_invalid_yaml(self, tmp_path):
        """Test loading an invalid YAML file."""
        config_file = tmp_path / "invalid.yaml"
        config_file.write_text("{ invalid yaml: [")

        with pytest.raises(ConfigError, match="parse"):
            load_config(str(config_file))

    def test_load_non_dict_yaml(self, tmp_path):
        """Test loading YAML that's not a dictionary."""
        config_file = tmp_path / "list.yaml"
        with open(config_file, 'w') as f:
            yaml.dump(["item1", "item2"], f)

        with pytest.raises(ConfigError, match="dictionary"):
            load_config(str(config_file))


class TestApplyDefaults:
    """Test default value application."""

    def test_apply_defaults_empty_config(self):
        """Test applying defaults to empty config."""
        config = apply_defaults({})
        for key, value in DEFAULTS.items():
            assert config[key] == value

    def test_apply_defaults_partial_config(self):
        """Test applying defaults preserves existing values."""
        config = {"benchmark": "test", "seed": 42}
        result = apply_defaults(config)

        assert result["benchmark"] == "test"
        assert result["seed"] == 42
        assert result["log_level"] == DEFAULTS["log_level"]

    def test_apply_defaults_null_values(self):
        """Test that null values are replaced with defaults."""
        config = {"benchmark": "test", "campaign_name": None}
        result = apply_defaults(config)

        assert result["campaign_name"] == DEFAULTS["campaign_name"]


class TestRequiredFields:
    """Test validation of required fields."""

    def test_validate_minimal_config(self):
        """Test validation passes for minimal valid config."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        validate_config(config)  # Should not raise

    def test_validate_missing_required_field(self):
        """Test validation fails when required field is missing."""
        for field in REQUIRED_FIELDS:
            config = MINIMAL_CONFIG.copy()
            del config[field]
            config = apply_defaults(config)

            with pytest.raises(ConfigValidationError, match=f"Missing required"):
                validate_config(config)


class TestBenchmarkValidation:
    """Test benchmark field validation."""

    def test_validate_benchmark_empty_string(self):
        """Test validation fails for empty benchmark string."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["benchmark"] = ""

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)

    def test_validate_benchmark_not_string(self):
        """Test validation fails for non-string benchmark."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["benchmark"] = 123

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)

    def test_validate_benchmark_whitespace(self):
        """Test validation fails for whitespace-only benchmark."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["benchmark"] = "   "

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)


class TestSeedValidation:
    """Test seed field validation."""

    def test_validate_seed_negative(self):
        """Test validation fails for negative seed."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["seed"] = -1

        with pytest.raises(ConfigValidationError, match="non-negative"):
            validate_config(config)

    def test_validate_seed_not_integer(self):
        """Test validation fails for non-integer seed."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["seed"] = 42.5

        with pytest.raises(ConfigValidationError, match="non-negative integer"):
            validate_config(config)

    def test_validate_seed_zero(self):
        """Test validation passes for seed=0."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["seed"] = 0

        validate_config(config)  # Should not raise


class TestNumInjectionsValidation:
    """Test num_injections field validation."""

    def test_validate_num_injections_zero(self):
        """Test validation fails for zero injections."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["num_injections"] = 0

        with pytest.raises(ConfigValidationError, match="positive integer"):
            validate_config(config)

    def test_validate_num_injections_negative(self):
        """Test validation fails for negative injections."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["num_injections"] = -10

        with pytest.raises(ConfigValidationError, match="positive integer"):
            validate_config(config)

    def test_validate_num_injections_not_integer(self):
        """Test validation fails for non-integer injections."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["num_injections"] = 100.5

        with pytest.raises(ConfigValidationError, match="positive integer"):
            validate_config(config)


class TestTargetTypesValidation:
    """Test target_types field validation."""

    def test_validate_target_types_empty(self):
        """Test validation fails for empty target_types."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["target_types"] = []

        with pytest.raises(ConfigValidationError, match="non-empty list"):
            validate_config(config)

    def test_validate_target_types_invalid(self):
        """Test validation fails for invalid target type."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["target_types"] = ["invalid"]

        with pytest.raises(ConfigValidationError, match="Invalid target_type"):
            validate_config(config)

    def test_validate_mixed_target_keys_rejected(self):
        """One campaign = one fault: register + memory keys together raise."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["target_types"] = ["memory"]
        config["fault_target"] = "memory"
        config["memory_start"] = 0x80000000
        config["memory_end"] = 0x80001000
        # target_registers left over from a register config is the mistake.

        with pytest.raises(ConfigValidationError, match="does not use these keys"):
            validate_config(config)


class TestRegisterTargetValidation:
    """Test register-specific validation."""

    def test_validate_register_missing_target_registers(self):
        """Test validation fails when target_registers missing for register injection."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        del config["target_registers"]

        with pytest.raises(ConfigValidationError, match="target_registers is required"):
            validate_config(config)

    def test_validate_register_empty_target_registers(self):
        """Test validation fails for empty target_registers."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["target_registers"] = []

        with pytest.raises(ConfigValidationError, match="non-empty list"):
            validate_config(config)

    def test_validate_auto_directive_without_target_registers(self):
        """auto_registers: true makes target_registers optional (pool-only)."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        del config["target_registers"]
        config["auto_registers"] = True

        validate_config(config)  # must not raise

    def test_validate_auto_directive_with_extras(self):
        """auto_registers: true with a target_registers list of extras is valid."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["auto_registers"] = True
        config["target_registers"] = ["pc"]

        validate_config(config)  # must not raise

    def test_validate_auto_must_be_bool(self):
        """auto_registers must be a boolean."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["auto_registers"] = "yes"

        with pytest.raises(ConfigValidationError,
                           match="auto_registers must be a boolean"):
            validate_config(config)

    def test_validate_auto_directive_empty_extras_rejected(self):
        """auto_registers: true with an empty target_registers list is rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["auto_registers"] = True
        config["target_registers"] = []

        with pytest.raises(ConfigValidationError, match="non-empty list"):
            validate_config(config)


class TestMemoryTargetValidation:
    """Test memory-specific validation."""

    @staticmethod
    def _memory_config():
        """A clean memory config: no leftover register keys."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["target_types"] = ["memory"]
        config["fault_target"] = "memory"
        config.pop("target_registers", None)
        return config

    def test_validate_memory_missing_start(self):
        """Test validation fails when memory_start missing for memory injection."""
        config = self._memory_config()

        with pytest.raises(ConfigValidationError, match="memory_start is required"):
            validate_config(config)

    def test_validate_memory_missing_end(self):
        """Test validation fails when memory_end missing for memory injection."""
        config = self._memory_config()
        config["memory_start"] = 0x80000000

        with pytest.raises(ConfigValidationError, match="memory_end is required"):
            validate_config(config)

    def test_validate_memory_range_invalid(self):
        """Test validation fails when memory_end <= memory_start."""
        config = self._memory_config()
        config["memory_start"] = 0x80001000
        config["memory_end"] = 0x80000000

        with pytest.raises(ConfigValidationError, match="must be greater than"):
            validate_config(config)

    def test_validate_memory_hex_strings(self):
        """Test validation passes for hex string memory addresses."""
        config = self._memory_config()
        config["memory_start"] = "0x80000000"
        config["memory_end"] = "0x80001000"

        validate_config(config)  # Should not raise

    def test_validate_memory_section_names(self):
        """Test validation passes for section name memory addresses."""
        config = self._memory_config()
        config["memory_start"] = ".data"
        config["memory_end"] = ".bss"

        validate_config(config)  # Should not raise

    def test_validate_memory_access_size_invalid(self):
        """Test validation fails for invalid memory access size."""
        config = self._memory_config()
        config["memory_start"] = 0x80000000
        config["memory_end"] = 0x80001000
        config["memory_access_size"] = 3

        with pytest.raises(ConfigValidationError, match="memory_access_size"):
            validate_config(config)


class TestFaultModelValidation:
    """Test fault_model field validation."""

    def test_validate_fault_model_invalid(self):
        """Test validation fails for invalid fault model."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["fault_model"] = "invalid_model"

        with pytest.raises(ConfigValidationError, match="Invalid fault_model"):
            validate_config(config)

    def test_validate_fault_models_all_valid(self):
        """Test validation passes for all valid fault models."""
        valid_models = ["single_bit_flip", "stuck_at_0", "stuck_at_1"]

        for model in valid_models:
            config = apply_defaults(MINIMAL_CONFIG.copy())
            config["fault_model"] = model
            validate_config(config)  # Should not raise


class TestBitWidthValidation:
    """Test bit_width field validation."""

    def test_validate_bit_width_invalid(self):
        """Test validation fails for invalid bit width."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["bit_width"] = 24

        with pytest.raises(ConfigValidationError, match="bit_width"):
            validate_config(config)

    def test_validate_bit_widths_all_valid(self):
        """Test validation passes for all valid bit widths."""
        valid_widths = [8, 16, 32, 64]

        for width in valid_widths:
            config = apply_defaults(MINIMAL_CONFIG.copy())
            config["bit_width"] = width
            validate_config(config)  # Should not raise


class TestTimeoutValidation:
    """Test timeout field validation."""

    def test_validate_timeout_zero(self):
        """Test validation fails for zero timeout."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = 0

        with pytest.raises(ConfigValidationError, match="positive number"):
            validate_config(config)

    def test_validate_timeout_negative(self):
        """Test validation fails for negative timeout."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = -5

        with pytest.raises(ConfigValidationError, match="positive number"):
            validate_config(config)

    def test_validate_timeout_float(self):
        """Test validation passes for float timeout."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = 30.5

        validate_config(config)  # Should not raise

    def test_validate_timeout_auto(self):
        """Test validation passes for timeout='auto' (golden-derived)."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = "auto"

        validate_config(config)  # Should not raise

    def test_validate_timeout_auto_case_insensitive(self):
        """Test 'AUTO' / 'Auto' are accepted."""
        for val in ("AUTO", "Auto", " auto "):
            config = apply_defaults(MINIMAL_CONFIG.copy())
            config["timeout"] = val
            validate_config(config)  # Should not raise

    def test_validate_timeout_bad_string(self):
        """Test a non-'auto' string is rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = "forever"

        with pytest.raises(ConfigValidationError, match='"auto"'):
            validate_config(config)

    def test_validate_timeout_factor_negative(self):
        """Test validation fails for non-positive timeout_factor."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timeout"] = "auto"
        config["timeout_factor"] = -1

        with pytest.raises(ConfigValidationError, match="timeout_factor"):
            validate_config(config)


class TestInstructionRangeValidation:
    """Test min/max instruction validation."""

    def test_validate_min_instructions_negative(self):
        """Test validation fails for negative min_instructions."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["min_instructions"] = -10

        with pytest.raises(ConfigValidationError, match="non-negative"):
            validate_config(config)

    def test_validate_max_instructions_less_than_min(self):
        """Test validation fails when max < min."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["min_instructions"] = 1000
        config["max_instructions"] = 500

        with pytest.raises(ConfigValidationError, match="must be greater than"):
            validate_config(config)

    def test_validate_max_instructions_equal_to_min(self):
        """Test validation fails when max == min."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["min_instructions"] = 1000
        config["max_instructions"] = 1000

        with pytest.raises(ConfigValidationError, match="must be greater than"):
            validate_config(config)


class TestPortValidation:
    """Test port number validation."""

    def test_validate_gdb_port_invalid_range(self):
        """Test validation fails for invalid GDB port range."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["gdb_port"] = 70000

        with pytest.raises(ConfigValidationError, match="between 1 and 65535"):
            validate_config(config)

    def test_validate_qmp_port_invalid_range(self):
        """Test validation fails for invalid QMP port range."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["qmp_port"] = 0

        with pytest.raises(ConfigValidationError, match="between 1 and 65535"):
            validate_config(config)

    def test_validate_ports_identical(self):
        """Test validation fails when GDB and QMP ports are the same."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["gdb_port"] = 1234
        config["qmp_port"] = 1234

        with pytest.raises(ConfigValidationError, match="must be different"):
            validate_config(config)


class TestLogLevelValidation:
    """Test log_level field validation."""

    def test_validate_log_level_invalid(self):
        """Test validation fails for invalid log level."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["log_level"] = "TRACE"

        with pytest.raises(ConfigValidationError, match="Invalid log_level"):
            validate_config(config)

    def test_validate_log_levels_all_valid(self):
        """Test validation passes for all valid log levels."""
        valid_levels = ["DEBUG", "INFO", "WARNING", "ERROR"]

        for level in valid_levels:
            config = apply_defaults(MINIMAL_CONFIG.copy())
            config["log_level"] = level
            validate_config(config)  # Should not raise


class TestIntegration:
    """Integration tests with real config files."""

    def test_load_template_config(self):
        """Test loading the template configuration file."""
        template_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "fim",
            "configs",
            "template.yaml"
        )

        # Template may not pass validation (has null/example values)
        # but should parse without errors
        try:
            with open(template_path, 'r') as f:
                config = yaml.safe_load(f)
            assert isinstance(config, dict)
        except FileNotFoundError:
            pytest.skip("Template config not found")

    def test_load_quicksort_dmr_config(self):
        """Test loading the quicksort_dmr configuration file."""
        quicksort_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "fim",
            "configs",
            "quicksort_dmr.yaml"
        )

        try:
            config = load_config(quicksort_path)
            assert config["benchmark"] == "quicksort_dmr"
            assert config["fault_model"] == "single_bit_flip"
            assert "register" in config["target_types"]
        except FileNotFoundError:
            pytest.skip("Quicksort DMR config not found")


class TestObservableOutputsValidation:
    """Test observable_outputs configuration validation."""

    def test_observable_outputs_not_required(self):
        """Test that observable_outputs is optional."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        validate_config(config)  # Should not raise

    def test_observable_outputs_null(self):
        """Test that null observable_outputs is valid."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = None
        validate_config(config)  # Should not raise

    def test_observable_outputs_not_dict(self):
        """Test validation fails if observable_outputs is not a dict."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = "invalid"

        with pytest.raises(ConfigValidationError, match="must be a dictionary"):
            validate_config(config)

    def test_observable_outputs_empty(self):
        """Test validation fails if neither variables nor memory_regions present."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {}

        with pytest.raises(ConfigValidationError, match="at least one of"):
            validate_config(config)

    def test_observable_outputs_invalid_comparison(self):
        """Test validation fails for invalid comparison mode."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "comparison": "invalid",
            "variables": [{"name": "var1"}]
        }

        with pytest.raises(ConfigValidationError, match="Invalid comparison mode"):
            validate_config(config)

    def test_observable_outputs_valid_comparison_modes(self):
        """Test validation passes for valid comparison modes."""
        for mode in ["exact", "tolerance"]:
            config = apply_defaults(MINIMAL_CONFIG.copy())
            config["observable_outputs"] = {
                "comparison": mode,
                "variables": [{"name": "var1"}]
            }
            validate_config(config)  # Should not raise


class TestObservableOutputsVariables:
    """Test observable_outputs variables section validation."""

    def test_variables_not_list(self):
        """Test validation fails if variables is not a list."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": "invalid"
        }

        with pytest.raises(ConfigValidationError, match="must be a list"):
            validate_config(config)

    def test_variables_empty_list(self):
        """Test validation fails for empty variables list."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": []
        }

        with pytest.raises(ConfigValidationError, match="must not be empty"):
            validate_config(config)

    def test_variables_item_not_dict(self):
        """Test validation fails if variable item is not a dict."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": ["invalid"]
        }

        with pytest.raises(ConfigValidationError, match="must be a dictionary"):
            validate_config(config)

    def test_variables_missing_name(self):
        """Test validation fails if variable missing 'name' field."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"type": "int"}]
        }

        with pytest.raises(ConfigValidationError, match="must have 'name' field"):
            validate_config(config)

    def test_variables_empty_name(self):
        """Test validation fails for empty variable name."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": ""}]
        }

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)

    def test_variables_name_not_string(self):
        """Test validation fails if variable name is not a string."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": 123}]
        }

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)

    def test_variables_type_not_string(self):
        """Test validation fails if variable type is not a string."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "var1", "type": 123}]
        }

        with pytest.raises(ConfigValidationError, match="must be a string"):
            validate_config(config)

    def test_variables_tolerance_not_number(self):
        """Test validation fails if tolerance is not a number."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "var1", "tolerance": "invalid"}]
        }

        with pytest.raises(ConfigValidationError, match="must be a number"):
            validate_config(config)

    def test_variables_tolerance_negative(self):
        """Test validation fails for negative tolerance."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "var1", "tolerance": -0.01}]
        }

        with pytest.raises(ConfigValidationError, match="non-negative"):
            validate_config(config)

    def test_variables_valid_minimal(self):
        """Test validation passes for minimal valid variable."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "sorted_array"}]
        }
        validate_config(config)  # Should not raise

    def test_variables_valid_full(self):
        """Test validation passes for fully specified variable."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "comparison": "tolerance",
            "variables": [
                {
                    "name": "result",
                    "type": "double",
                    "tolerance": 0.0001
                }
            ]
        }
        validate_config(config)  # Should not raise

    def test_variables_multiple(self):
        """Test validation passes for multiple variables."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [
                {"name": "var1", "type": "int"},
                {"name": "var2", "type": "int[100]"},
                {"name": "var3"}
            ]
        }
        validate_config(config)  # Should not raise


class TestFaultTargetUnification:
    """
    Single canonical `fault_target` key with the full
    fault-injection taxonomy. `target_types: [...]` accepted as
    backward-compat alias and auto-promoted to fault_target.
    """

    def _base(self, **overrides):
        """
        Build a minimal valid config with NO target-specific keys.

        One campaign = one fault type, so the base carries neither
        target_registers nor memory_start/end; each test supplies only the
        keys its own fault family needs. (Pre-loading every key here would
        trip the cross-target isolation guard.)
        """
        cfg = {
            "benchmark": "fibonacci",
            "seed": 7,
            "num_injections": 10,
            "fault_model": "single_bit_flip",
            "timeout": 60,
        }
        cfg.update(overrides)
        return apply_defaults(cfg)

    # ── Cache + DRAM + tier-3 targets accepted (no extra keys needed) ──

    def test_accepts_fault_target_cache_l1d(self):
        validate_config(self._base(fault_target="cache_l1d"))

    def test_accepts_fault_target_cache_l1i(self):
        validate_config(self._base(fault_target="cache_l1i"))

    def test_accepts_fault_target_cache_l2(self):
        validate_config(self._base(fault_target="cache_l2"))

    def test_accepts_fault_target_dram(self):
        validate_config(self._base(fault_target="dram"))

    def test_accepts_fault_target_tlb(self):
        validate_config(self._base(fault_target="tlb"))

    def test_accepts_fault_target_register(self):
        validate_config(self._base(fault_target="register",
                                   target_registers=["x10"]))

    def test_accepts_fault_target_memory(self):
        validate_config(self._base(fault_target="memory",
                                   memory_start="0x80000000",
                                   memory_end="0x80010000"))

    # ── Rejection of garbage ────────────────────────────────────────

    def test_rejects_unknown_fault_target(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._base(fault_target="frobnicator"))
        msg = str(excinfo.value)
        assert "frobnicator" in msg
        assert "Invalid fault_target" in msg
        # The error must list the allowed values so the user knows what to fix.
        assert "cache_l1d" in msg or "Valid values" in msg

    def test_rejects_empty_fault_target(self):
        with pytest.raises(ConfigValidationError):
            validate_config(self._base(fault_target="   "))

    def test_rejects_non_string_fault_target(self):
        with pytest.raises(ConfigValidationError):
            validate_config(self._base(fault_target=42))

    # ── Back-compat: target_types alone works ───────────────────────

    def test_target_types_alone_register_synthesises_fault_target(self):
        cfg = self._base(target_registers=["x10"])
        cfg.pop("fault_target", None)
        cfg["target_types"] = ["register"]
        out = apply_defaults(cfg)
        assert out["fault_target"] == "register"
        validate_config(out)  # must not raise

    def test_target_types_alone_cache_l1d_synthesises_fault_target(self):
        cfg = self._base()
        cfg.pop("fault_target", None)
        cfg["target_types"] = ["cache_l1d"]
        out = apply_defaults(cfg)
        assert out["fault_target"] == "cache_l1d"
        validate_config(out)

    # ── Back-compat: fault_target alone mirrors back to target_types ─

    def test_fault_target_alone_mirrors_to_target_types(self):
        cfg = self._base(fault_target="cache_l1d")
        cfg.pop("target_types", None)
        out = apply_defaults(cfg)
        assert out["target_types"] == ["cache_l1d"]
        assert out["fault_target"] == "cache_l1d"
        validate_config(out)

    # ── Conflict resolution: fault_target wins ──────────────────────

    def test_fault_target_wins_when_both_present(self):
        """When YAML carries both keys, fault_target is authoritative."""
        cfg = self._base()
        cfg["fault_target"] = "cache_l1d"
        cfg["target_types"] = ["register"]   # stale target_types value
        out = apply_defaults(cfg)
        # apply_defaults reconciles target_types to match fault_target
        assert out["target_types"] == ["cache_l1d"]
        assert out["fault_target"] == "cache_l1d"

    # ── Symmetry: VALID_FAULT_TARGETS == VALID_TARGET_TYPES ─────────

    def test_target_types_allowlist_matches_fault_target_allowlist(self):
        """
        Invariant: VALID_TARGET_TYPES IS VALID_FAULT_TARGETS.
        Renaming/widening one without the other is the bug this catches.
        """
        from fim.utils.config import VALID_FAULT_TARGETS, VALID_TARGET_TYPES
        assert VALID_TARGET_TYPES == VALID_FAULT_TARGETS


class TestFriendlyAliasesAndIsolation:
    """
    `fault:` alias + `section:` sugar + cross-target key isolation.

    These keep the per-benchmark fim.yaml and the batch campaign file on
    one vocabulary, and make config mistakes (typos, conflicting keys,
    leftover keys from another fault type) fail loudly instead of running
    the wrong campaign silently.
    """

    def _base(self, **overrides):
        cfg = {
            "benchmark": "fibonacci",
            "seed": 7,
            "num_injections": 10,
            "fault_model": "single_bit_flip",
            "timeout": 60,
            "observable_outputs": {
                "comparison": "exact",
                "variables": [{"name": "result"}],
            },
        }
        cfg.update(overrides)
        return cfg

    def _validate(self, **overrides):
        return validate_config(apply_defaults(self._base(**overrides)))

    # ── fault: alias ────────────────────────────────────────────────

    def test_fault_alias_maps_to_fault_target(self):
        cfg = apply_defaults(self._base(fault="memory", section=".bss"))
        assert cfg["fault_target"] == "memory"

    def test_fault_alias_register(self):
        self._validate(fault="register", target_registers=["a0"])

    # ── section: sugar ──────────────────────────────────────────────

    def test_section_sugar_fills_both_ends(self):
        cfg = apply_defaults(self._base(fault="memory", section=".bss"))
        assert cfg["memory_start"] == ".bss"
        assert cfg["memory_end"] == ".bss"

    def test_section_sugar_validates(self):
        self._validate(fault="memory", section=".data")

    # ── conflicts ───────────────────────────────────────────────────

    def test_fault_conflicts_with_fault_target(self):
        with pytest.raises(ConfigValidationError, match="conflicts"):
            self._validate(fault="memory", fault_target="register",
                           section=".bss")

    def test_section_conflicts_with_memory_start(self):
        with pytest.raises(ConfigValidationError, match="conflicts"):
            self._validate(fault="memory", section=".bss",
                           memory_start="0x80001000")

    # ── cross-target key isolation (the "don't mix" rule) ───────────

    def test_register_with_memory_keys_rejected(self):
        with pytest.raises(ConfigValidationError, match="does not use these keys"):
            self._validate(fault="register", target_registers=["a0"],
                           memory_start=".bss")

    def test_memory_with_register_keys_rejected(self):
        with pytest.raises(ConfigValidationError, match="does not use these keys"):
            self._validate(fault="memory", section=".bss",
                           target_registers=["a0"])

    def test_register_with_cache_keys_rejected(self):
        with pytest.raises(ConfigValidationError, match="does not use these keys"):
            self._validate(fault="register", target_registers=["a0"],
                           cache_set=3)

    def test_cache_target_accepts_cache_keys(self):
        self._validate(fault="cache_l1d", cache_set=3, cache_way=1)

    def test_ecc_parity_accepts_cache_keys(self):
        # The old narrow guard rejected this; ecc_parity_* is a cache family.
        self._validate(fault="ecc_parity_l1d", cache_set=3)

    def test_dram_takes_no_family_keys(self):
        self._validate(fault="dram")

    # ── wrong values (typos) fail loudly ────────────────────────────

    def test_fault_value_typo_rejected(self):
        with pytest.raises(ConfigValidationError, match="Invalid fault_target"):
            self._validate(fault="registr", target_registers=["a0"])

    def test_fault_model_typo_rejected(self):
        with pytest.raises(ConfigValidationError, match="Invalid fault_model"):
            self._validate(fault="register", target_registers=["a0"],
                           fault_model="single_bit_flpi")

    def test_section_key_typo_does_not_silently_pass(self):
        # `sektion:` is ignored as an unknown key, but the missing real
        # section then trips the required-field check -- it fails, not runs.
        with pytest.raises(ConfigValidationError):
            self._validate(fault="memory", sektion=".bss")


class TestObservableOutputsTypeSemantic:
    """
    Semantic validation of `type:` strings.

    The validator must reject unknown base types, unsupported C
    constructs (struct/union/bitfield), and empty type strings AT
    CAMPAIGN SETUP - never let them slip through to runtime where
    they'd silently produce corrupt verdicts.
    """

    def _wrap(self, var_type):
        """Build a minimal valid config with a single typed variable."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "result", "type": var_type}]
        }
        return config

    def test_accepts_known_scalar(self):
        validate_config(self._wrap("int"))
        validate_config(self._wrap("unsigned long"))
        validate_config(self._wrap("double"))
        validate_config(self._wrap("uint64_t"))

    def test_accepts_known_array(self):
        validate_config(self._wrap("int[100]"))
        validate_config(self._wrap("double[8]"))
        validate_config(self._wrap("unsigned long[64]"))
        validate_config(self._wrap("uint64_t[3][4]"))   # matrix

    def test_accepts_qualified_type(self):
        validate_config(self._wrap("volatile int"))
        validate_config(self._wrap("const double[8]"))
        validate_config(self._wrap("volatile unsigned long[64]"))

    def test_accepts_pointer(self):
        validate_config(self._wrap("int*"))
        validate_config(self._wrap("char *"))
        validate_config(self._wrap("void * restrict"))

    def test_rejects_unknown_base_type(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("frobnicator_t"))
        msg = str(excinfo.value)
        assert "frobnicator_t" in msg
        assert "unknown base type" in msg
        assert "variables[0].type" in msg

    def test_rejects_unknown_array_base(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("frobnicator_t[8]"))
        assert "frobnicator_t" in str(excinfo.value)

    def test_rejects_typo_in_base_type(self):
        # 'usnigned' should be caught (typo for 'unsigned')
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("usnigned long"))
        assert "usnigned" in str(excinfo.value)

    def test_rejects_struct(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("struct foo"))
        msg = str(excinfo.value)
        assert "struct" in msg
        assert "scalar observables" in msg

    def test_rejects_union(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("union bar"))
        assert "union" in str(excinfo.value)

    def test_rejects_bitfield(self):
        # Bitfield-style syntax - the colon is the giveaway
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("unsigned x : 3"))
        assert "bitfield" in str(excinfo.value).lower()

    def test_rejects_empty_type_string(self):
        with pytest.raises(ConfigValidationError) as excinfo:
            validate_config(self._wrap("   "))
        assert "non-empty" in str(excinfo.value)


class TestObservableOutputsMemoryRegions:
    """Test observable_outputs memory_regions section validation."""

    def test_memory_regions_not_list(self):
        """Test validation fails if memory_regions is not a list."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": "invalid"
        }

        with pytest.raises(ConfigValidationError, match="must be a list"):
            validate_config(config)

    def test_memory_regions_empty_list(self):
        """Test validation fails for empty memory_regions list."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": []
        }

        with pytest.raises(ConfigValidationError, match="must not be empty"):
            validate_config(config)

    def test_memory_regions_item_not_dict(self):
        """Test validation fails if region item is not a dict."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": ["invalid"]
        }

        with pytest.raises(ConfigValidationError, match="must be a dictionary"):
            validate_config(config)

    def test_memory_regions_missing_address(self):
        """Test validation fails if region missing 'address' field."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [{"size": 100, "name": "buffer"}]
        }

        with pytest.raises(ConfigValidationError, match="must have 'address' field"):
            validate_config(config)

    def test_memory_regions_invalid_address_string(self):
        """Test validation fails for invalid address string."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": "invalid", "size": 100, "name": "buffer"}
            ]
        }

        with pytest.raises(ConfigValidationError, match="not a valid integer or hex string"):
            validate_config(config)

    def test_memory_regions_address_wrong_type(self):
        """Test validation fails if address is wrong type."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": [], "size": 100, "name": "buffer"}
            ]
        }

        with pytest.raises(ConfigValidationError, match="must be an integer or hex string"):
            validate_config(config)

    def test_memory_regions_missing_size(self):
        """Test validation fails if region missing 'size' field."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [{"address": 0x80000000, "name": "buffer"}]
        }

        with pytest.raises(ConfigValidationError, match="must have 'size' field"):
            validate_config(config)

    def test_memory_regions_zero_size(self):
        """Test validation fails for zero size."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": 0x80000000, "size": 0, "name": "buffer"}
            ]
        }

        with pytest.raises(ConfigValidationError, match="positive integer"):
            validate_config(config)

    def test_memory_regions_negative_size(self):
        """Test validation fails for negative size."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": 0x80000000, "size": -100, "name": "buffer"}
            ]
        }

        with pytest.raises(ConfigValidationError, match="positive integer"):
            validate_config(config)

    def test_memory_regions_missing_name(self):
        """Test validation fails if region missing 'name' field."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [{"address": 0x80000000, "size": 100}]
        }

        with pytest.raises(ConfigValidationError, match="must have 'name' field"):
            validate_config(config)

    def test_memory_regions_empty_name(self):
        """Test validation fails for empty region name."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": 0x80000000, "size": 100, "name": ""}
            ]
        }

        with pytest.raises(ConfigValidationError, match="non-empty string"):
            validate_config(config)

    def test_memory_regions_valid_hex_address(self):
        """Test validation passes for hex string address."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": "0x80001000", "size": 400, "name": "output_buffer"}
            ]
        }
        validate_config(config)  # Should not raise

    def test_memory_regions_valid_int_address(self):
        """Test validation passes for integer address."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": 2147487744, "size": 400, "name": "output_buffer"}
            ]
        }
        validate_config(config)  # Should not raise

    def test_memory_regions_multiple(self):
        """Test validation passes for multiple memory regions."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "memory_regions": [
                {"address": 0x80001000, "size": 400, "name": "buffer1"},
                {"address": "0x80002000", "size": 64, "name": "buffer2"}
            ]
        }
        validate_config(config)  # Should not raise


class TestObservableOutputsBackwardCompatibility:
    """Test backward compatibility of observable_outputs."""

    def test_old_config_without_observable_outputs(self):
        """Test that configs without observable_outputs still work."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        validate_config(config)  # Should not raise

    def test_mixed_variables_and_memory_regions(self):
        """Test validation passes when both variables and memory_regions present."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["observable_outputs"] = {
            "variables": [{"name": "var1"}],
            "memory_regions": [
                {"address": 0x80000000, "size": 100, "name": "region1"}
            ]
        }
        validate_config(config)  # Should not raise


class TestResultsConfiguration:
    """Test results configuration section."""

    def test_results_config_defaults(self):
        """Test that default results configuration is applied correctly."""
        config = apply_defaults(MINIMAL_CONFIG.copy())

        # Check that results section is present with defaults
        assert "results" in config
        results = config["results"]

        # Verify default values
        assert results["save_per_injection"] is True
        assert results["save_uart_output"] is True
        assert results["save_register_dump"] is False
        assert results["save_observable_state"] is True

    def test_results_config_override(self):
        """Test that custom results configuration overrides defaults."""
        config = MINIMAL_CONFIG.copy()
        config["results"] = {
            "save_per_injection": False,
            "save_uart_output": False,
            "save_register_dump": True,
            "save_observable_state": False,
        }

        config = apply_defaults(config)
        validate_config(config)

        # Verify custom values
        results = config["results"]
        assert results["save_per_injection"] is False
        assert results["save_uart_output"] is False
        assert results["save_register_dump"] is True
        assert results["save_observable_state"] is False

    def test_results_config_partial_override(self):
        """Test that partial results configuration merges with defaults."""
        config = MINIMAL_CONFIG.copy()
        config["results"] = {
            "save_register_dump": True,
        }

        config = apply_defaults(config)
        validate_config(config)

        # Verify merged values
        results = config["results"]
        assert results["save_per_injection"] is True  # Default
        assert results["save_uart_output"] is True  # Default
        assert results["save_register_dump"] is True  # Overridden
        assert results["save_observable_state"] is True  # Default

    def test_results_backward_compat(self):
        """Test that old configs without results section still work."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        validate_config(config)  # Should not raise

        # Defaults should be applied
        assert "results" in config
        assert config["results"]["save_per_injection"] is True

    def test_results_validation_not_dict(self):
        """Test that results must be a dictionary."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = "not a dict"

        with pytest.raises(ConfigValidationError, match="results must be a dictionary"):
            validate_config(config)

    def test_results_save_per_injection_not_bool(self):
        """Test that save_per_injection must be boolean."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_per_injection": "yes",
        }

        with pytest.raises(ConfigValidationError, match="save_per_injection must be a boolean"):
            validate_config(config)

    def test_results_save_uart_output_not_bool(self):
        """Test that save_uart_output must be boolean."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_uart_output": 1,
        }

        with pytest.raises(ConfigValidationError, match="save_uart_output must be a boolean"):
            validate_config(config)

    def test_results_save_register_dump_not_bool(self):
        """Test that save_register_dump must be boolean."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_register_dump": "false",
        }

        with pytest.raises(ConfigValidationError, match="save_register_dump must be a boolean"):
            validate_config(config)

    def test_results_save_observable_state_not_bool(self):
        """Test that save_observable_state must be boolean."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_observable_state": 0,
        }

        with pytest.raises(ConfigValidationError, match="save_observable_state must be a boolean"):
            validate_config(config)

    def test_results_all_disabled(self):
        """Test that all results saving can be disabled."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_per_injection": False,
            "save_uart_output": False,
            "save_register_dump": False,
            "save_observable_state": False,
        }

        validate_config(config)  # Should not raise

    def test_results_all_enabled(self):
        """Test that all results saving can be enabled."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["results"] = {
            "save_per_injection": True,
            "save_uart_output": True,
            "save_register_dump": True,
            "save_observable_state": True,
        }

        validate_config(config)  # Should not raise


# ==============================================================================
# Test Injection Mode Validation
# ==============================================================================

class TestInjectionModeValidation:
    """Test injection_mode field validation."""

    def test_injection_mode_timer_valid(self):
        """Test that injection_mode='timer' is valid."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["injection_mode"] = "timer"

        validate_config(config)  # Should not raise

    def test_injection_mode_stepi_valid(self):
        """Test that injection_mode='stepi' is valid."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["injection_mode"] = "stepi"

        validate_config(config)  # Should not raise

    def test_injection_mode_breakpoint_valid(self):
        """Test that injection_mode='breakpoint' is valid."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["injection_mode"] = "breakpoint"

        validate_config(config)  # Should not raise

    def test_injection_mode_invalid(self):
        """Test that invalid injection_mode values are rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["injection_mode"] = "invalid_mode"

        with pytest.raises(ConfigValidationError, match="Invalid injection_mode 'invalid_mode'"):
            validate_config(config)

    def test_timer_scale_factor_positive(self):
        """Test that timer_scale_factor must be positive."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timer_scale_factor"] = 0.00001

        validate_config(config)  # Should not raise

    def test_timer_scale_factor_negative(self):
        """Test that negative timer_scale_factor is rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timer_scale_factor"] = -0.00001

        with pytest.raises(ConfigValidationError, match="timer_scale_factor must be a positive number"):
            validate_config(config)

    def test_timer_scale_factor_zero(self):
        """Test that zero timer_scale_factor is rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timer_scale_factor"] = 0

        with pytest.raises(ConfigValidationError, match="timer_scale_factor must be a positive number"):
            validate_config(config)

    def test_timer_scale_factor_not_number(self):
        """Test that non-numeric timer_scale_factor is rejected."""
        config = apply_defaults(MINIMAL_CONFIG.copy())
        config["timer_scale_factor"] = "not_a_number"

        with pytest.raises(ConfigValidationError, match="timer_scale_factor must be a positive number"):
            validate_config(config)


class TestSectionAliasExpansion:
    """The friendly `section:` key expands to a whole-section memory window."""

    def _mem_base(self):
        return {
            "benchmark": "serial_controller",
            "architecture": "riscv64",
            "seed": 1234,
            "num_injections": 5,
            "timeout": 120,
            "fault": "memory",
            "fault_model": "single_bit_flip",
        }

    def test_section_expands_to_memory_window(self):
        cfg = apply_defaults(dict(self._mem_base(), section=".bss"))
        assert cfg["fault_target"] == "memory"
        assert cfg["target_types"] == ["memory"]
        assert cfg["memory_start"] == ".bss"
        assert cfg["memory_end"] == ".bss"
        validate_config(cfg)  # should not raise

    def test_section_stack_expands_and_validates(self):
        cfg = apply_defaults(dict(self._mem_base(), section=".stack"))
        assert cfg["memory_start"] == ".stack"
        assert cfg["memory_end"] == ".stack"
        validate_config(cfg)  # resolution to addresses happens later in the campaign

    def test_section_does_not_clobber_explicit_endpoints(self):
        cfg = apply_defaults(dict(
            self._mem_base(), section=".bss",
            memory_start="0x1000", memory_end="0x2000",
        ))
        # Explicit endpoints win; section only fills missing ends.
        assert cfg["memory_start"] == "0x1000"
        assert cfg["memory_end"] == "0x2000"

    def test_bare_stack_without_dot_is_rejected(self):
        # Only dotted section names are treated as sections; bare 'stack'
        # falls through to the hex/int parser and is rejected. Use '.stack'.
        cfg = apply_defaults(dict(self._mem_base(), section="stack"))
        with pytest.raises(ConfigValidationError):
            validate_config(cfg)


class TestKeyAliases:
    """A key can be renamed for clarity without breaking the campaigns
    already written against the old name."""

    def _cfg(self, tmp_path, **extra):
        import yaml
        cfg = {"campaign_name": "t", "benchmark": "b", "seed": 1,
               "num_injections": 1, "timeout": 60, "target_types": ["memory"],
               "fault_model": "single_bit_flip", "injection_mode": "timer"}
        cfg.update(extra)
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(cfg))
        return str(path)

    def test_the_old_name_still_works(self, tmp_path):
        from fim.utils.config import load_config
        out = load_config(self._cfg(tmp_path, target_variable="result"))
        assert out["target_variable"] == "result"

    def test_the_clearer_name_resolves_to_it(self, tmp_path):
        """target_variable reads like a fault-model knob; it names the
        symbol whose bytes get flipped."""
        from fim.utils.config import load_config
        out = load_config(self._cfg(tmp_path, target_symbol="result"))
        assert out["target_variable"] == "result"
        assert "target_symbol" not in out

    def test_the_canonical_key_wins_if_both_appear(self, tmp_path):
        from fim.utils.config import load_config
        out = load_config(self._cfg(tmp_path, target_variable="canonical",
                                    target_symbol="alias"))
        assert out["target_variable"] == "canonical"


class TestResultsBlockKeys:
    """A misspelled key inside `results:` is refused: the campaign would
    otherwise run for hours and keep the outputs the user meant to turn off
    (or drop the ones they meant to keep)."""

    def _cfg(self, tmp_path, results):
        cfg = {"campaign_name": "t", "benchmark": "b", "seed": 1,
               "num_injections": 1, "timeout": 60, "target_types": ["memory"],
               "fault_model": "single_bit_flip", "injection_mode": "timer",
               "target_variable": "result", "results": results}
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(cfg))
        return str(path)

    def test_a_misspelled_results_key_is_refused(self, tmp_path):
        path = self._cfg(tmp_path, {"save_uart_outputt": False})
        with pytest.raises(ConfigValidationError) as exc:
            load_config(path)
        msg = str(exc.value)
        assert "results.save_uart_outputt" in msg
        assert "save_uart_output" in msg.replace("save_uart_outputt", "")

    def test_every_results_field_is_accepted(self, tmp_path):
        from fim.core.configuration.schema import RESULTS_FIELDS
        out = load_config(self._cfg(tmp_path, {k: False for k in RESULTS_FIELDS}))
        assert out["results"]["save_uart_output"] is False

    def test_an_annotation_inside_results_is_kept(self, tmp_path):
        out = load_config(self._cfg(tmp_path, {"x_note": "kept for people"}))
        assert out["results"]["x_note"] == "kept for people"


class TestFaultAndTargetTypesPrecedence:
    """`fault` and its list form `target_types` set to different values:
    `fault` decides (the generated key reference says so), while `fault`
    against a different `fault_target` is refused. The manual describes
    the same rules."""

    def _cfg(self, tmp_path, **extra):
        cfg = {"campaign_name": "t", "benchmark": "b", "seed": 1,
               "num_injections": 1, "timeout": 60,
               "fault_model": "single_bit_flip", "target_registers": ["x10"]}
        cfg.update(extra)
        path = tmp_path / "c.yaml"
        path.write_text(yaml.safe_dump(cfg))
        return str(path)

    def test_fault_wins_over_a_different_target_types(self, tmp_path):
        out = load_config(self._cfg(tmp_path, fault="register", target_types=["memory"]))
        assert out["fault_target"] == "register"
        assert out["target_types"] == ["register"]

    def test_fault_against_a_different_fault_target_is_refused(self, tmp_path):
        with pytest.raises(ConfigValidationError, match="conflicts with"):
            load_config(self._cfg(tmp_path, fault="register", fault_target="memory"))

    def test_the_manual_states_the_same_precedence(self):
        manual = (Path(__file__).resolve().parent.parent
                  / "docs" / "manual" / "campaign-configuration.md").read_text()
        sentence = next(s for s in manual.split("\n")
                        if s.startswith("`target_types: [register]`"))
        assert "`fault` wins" in sentence
        assert "`fault_target`" in sentence
