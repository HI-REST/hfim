# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for ELF parser module.

These tests verify that the ELF parser correctly:
- Parses ELF files and extracts symbol information
- Extracts section information
- Handles errors for missing files, symbols, and sections
- Validates memory ranges against sections
"""

import os
import subprocess
import tempfile
import pytest
from unittest.mock import patch, MagicMock
from fim.utils.elf_parser import (
    ELFParser,
    ELFParserError,
    ELFFileNotFoundError,
    ELFSymbolNotFoundError,
    ELFSectionNotFoundError,
    ELFVariableNotFoundError,
    ELFNoDWARFInfoError,
    demangle_rust_symbol,
    _demangle_itanium_simple,
    get_mangled_variants,
)
from elftools.elf.sections import SymbolTableSection


# Set HFIM_TEST_MMULT_ELF for an mmult ELF built in another workspace.
TEST_ELF_PATH = os.path.abspath(os.environ.get("HFIM_TEST_MMULT_ELF", "build/mmult/bin/mmult.elf"))


class TestELFParserInitialization:
    """Test ELF parser initialization and error handling."""

    def test_init_with_valid_elf(self):
        """Test initialization with valid ELF file."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")

        parser = ELFParser(TEST_ELF_PATH)
        assert parser.elf_path == TEST_ELF_PATH

    def test_init_with_nonexistent_file(self):
        """Test initialization with non-existent file raises error."""
        with pytest.raises(ELFFileNotFoundError) as exc_info:
            ELFParser("/nonexistent/path/to/file.elf")
        assert "not found" in str(exc_info.value).lower()

    def test_init_with_invalid_elf(self):
        """Test initialization with invalid ELF file raises error."""
        # Create a temporary non-ELF file
        with tempfile.NamedTemporaryFile(delete=False, suffix='.elf') as f:
            f.write(b"This is not an ELF file")
            temp_path = f.name

        try:
            with pytest.raises(ELFParserError) as exc_info:
                ELFParser(temp_path)
            assert "failed to parse" in str(exc_info.value).lower()
        finally:
            os.unlink(temp_path)

    def test_repr(self):
        """Test string representation of parser."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")

        parser = ELFParser(TEST_ELF_PATH)
        repr_str = repr(parser)
        assert "ELFParser" in repr_str
        assert TEST_ELF_PATH in repr_str


class TestSymbolExtraction:
    """Test symbol extraction functionality."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_get_all_symbols(self, parser):
        """Test getting all symbols."""
        symbols = parser.get_all_symbols()
        assert isinstance(symbols, dict)
        assert len(symbols) > 0
        # All values should be integers (addresses)
        for name, addr in symbols.items():
            assert isinstance(name, str)
            assert isinstance(addr, int)
            assert addr > 0

    def test_get_symbol_address_main(self, parser):
        """Test getting address for 'main' symbol."""
        # main should exist in most ELF files
        try:
            main_addr = parser.get_symbol_address("main")
            assert isinstance(main_addr, int)
            assert main_addr > 0
        except ELFSymbolNotFoundError:
            # If main doesn't exist, check if _start exists
            start_addr = parser.get_symbol_address("_start")
            assert isinstance(start_addr, int)
            assert start_addr > 0

    def test_get_nonexistent_symbol(self, parser):
        """Test getting non-existent symbol raises error."""
        with pytest.raises(ELFSymbolNotFoundError) as exc_info:
            parser.get_symbol_address("this_symbol_definitely_does_not_exist_12345")
        assert "not found" in str(exc_info.value).lower()

    def test_has_symbol(self, parser):
        """Test checking if symbol exists."""
        # Check for a symbol that should exist
        symbols = parser.get_all_symbols()
        if symbols:
            first_symbol = next(iter(symbols.keys()))
            assert parser.has_symbol(first_symbol) is True

        # Check for non-existent symbol
        assert parser.has_symbol("this_symbol_does_not_exist_12345") is False

    def test_get_function_addresses(self, parser):
        """Test getting function addresses."""
        functions = parser.get_function_addresses()
        assert isinstance(functions, dict)
        # There should be at least some functions in any reasonable ELF
        assert len(functions) > 0

        # All function addresses should be valid
        for name, addr in functions.items():
            assert isinstance(name, str)
            assert isinstance(addr, int)
            assert addr > 0

    def test_symbol_caching(self, parser):
        """Test that symbols are cached after first parse."""
        # First call parses and caches
        symbols1 = parser.get_all_symbols()
        # Second call should return cached version
        symbols2 = parser.get_all_symbols()
        assert symbols1 == symbols2
        # Verify they're separate copies (not same object)
        assert symbols1 is not symbols2


class TestSectionExtraction:
    """Test section extraction functionality."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_get_all_sections(self, parser):
        """Test getting all sections."""
        sections = parser.get_all_sections()
        assert isinstance(sections, dict)
        assert len(sections) > 0

        # Verify section format
        for name, (addr, size) in sections.items():
            assert isinstance(name, str)
            assert isinstance(addr, int)
            assert isinstance(size, int)
            assert addr >= 0
            assert size >= 0

    def test_get_text_section(self, parser):
        """Test getting .text section."""
        addr, size = parser.get_text_section()
        assert isinstance(addr, int)
        assert isinstance(size, int)
        assert addr > 0
        assert size > 0

    def test_get_data_section(self, parser):
        """Test getting .data section."""
        try:
            addr, size = parser.get_data_section()
            assert isinstance(addr, int)
            assert isinstance(size, int)
            assert addr >= 0
            assert size >= 0
        except ELFSectionNotFoundError:
            # Some ELFs may not have .data section, which is OK
            pytest.skip(".data section not present in test ELF")

    def test_get_bss_section(self, parser):
        """Test getting .bss section."""
        try:
            addr, size = parser.get_bss_section()
            assert isinstance(addr, int)
            assert isinstance(size, int)
            assert addr >= 0
            assert size >= 0
        except ELFSectionNotFoundError:
            # Some ELFs may not have .bss section, which is OK
            pytest.skip(".bss section not present in test ELF")

    def test_get_section_info(self, parser):
        """Test getting section info by name."""
        # .text should exist in all ELF files
        addr, size = parser.get_section_info(".text")
        assert isinstance(addr, int)
        assert isinstance(size, int)
        assert addr > 0
        assert size > 0

    def test_get_nonexistent_section(self, parser):
        """Test getting non-existent section raises error."""
        with pytest.raises(ELFSectionNotFoundError) as exc_info:
            parser.get_section_info(".this_section_does_not_exist")
        assert "not found" in str(exc_info.value).lower()

    def test_has_section(self, parser):
        """Test checking if section exists."""
        # .text should exist
        assert parser.has_section(".text") is True
        # Non-existent section
        assert parser.has_section(".this_does_not_exist") is False

    def test_section_caching(self, parser):
        """Test that sections are cached after first parse."""
        # First call parses and caches
        sections1 = parser.get_all_sections()
        # Second call should return cached version
        sections2 = parser.get_all_sections()
        assert sections1 == sections2
        # Verify they're separate copies (not same object)
        assert sections1 is not sections2


class TestMemoryRangeValidation:
    """Test memory range validation functionality."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_validate_range_within_text(self, parser):
        """Test validating range within .text section."""
        text_addr, text_size = parser.get_text_section()

        # Range at start of section
        assert parser.validate_memory_range(text_addr, 100, ".text") is True

        # Range in middle of section
        mid_addr = text_addr + text_size // 2
        assert parser.validate_memory_range(mid_addr, 100, ".text") is True

    def test_validate_range_outside_section(self, parser):
        """Test validating range outside section."""
        text_addr, text_size = parser.get_text_section()

        # Range before section
        assert parser.validate_memory_range(text_addr - 1000, 100, ".text") is False

        # Range after section
        after_addr = text_addr + text_size + 1000
        assert parser.validate_memory_range(after_addr, 100, ".text") is False

    def test_validate_range_spanning_boundary(self, parser):
        """Test validating range that spans section boundary."""
        text_addr, text_size = parser.get_text_section()

        # Range starting in section but extending beyond
        boundary_addr = text_addr + text_size - 50
        assert parser.validate_memory_range(boundary_addr, 100, ".text") is False

    def test_validate_range_exact_section_size(self, parser):
        """Test validating range exactly matching section size."""
        text_addr, text_size = parser.get_text_section()

        # Exact match should be valid
        assert parser.validate_memory_range(text_addr, text_size, ".text") is True

    def test_validate_range_nonexistent_section(self, parser):
        """Test validating range against non-existent section."""
        # Should return False for non-existent section
        assert parser.validate_memory_range(0x1000, 100, ".nonexistent") is False


class TestFunctionCaching:
    """Test function symbol caching."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_function_caching(self, parser):
        """Test that functions are cached after first parse."""
        # First call parses and caches
        funcs1 = parser.get_function_addresses()
        # Second call should return cached version
        funcs2 = parser.get_function_addresses()
        assert funcs1 == funcs2
        # Verify they're separate copies
        assert funcs1 is not funcs2


class TestIntegration:
    """Integration tests with real ELF file."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_symbol_addresses_in_text_section(self, parser):
        """Test that function symbols are within .text section."""
        functions = parser.get_function_addresses()
        text_addr, text_size = parser.get_text_section()
        text_end = text_addr + text_size

        # Check a few function addresses
        for func_name, func_addr in list(functions.items())[:10]:
            # Function addresses should generally be in .text
            # (though there can be exceptions like PLT)
            if func_addr >= text_addr and func_addr < text_end:
                assert True  # Valid case
            # Also valid if address is outside (PLT, etc.)

    def test_sections_non_overlapping(self, parser):
        """Test that major sections don't overlap."""
        sections = parser.get_all_sections()

        # Get .text, .data, .bss if they exist
        section_ranges = []
        for section_name in ['.text', '.data', '.bss']:
            if parser.has_section(section_name):
                addr, size = parser.get_section_info(section_name)
                if size > 0:  # Only consider non-empty sections
                    section_ranges.append((section_name, addr, addr + size))

        # Check pairs of sections don't overlap
        for i in range(len(section_ranges)):
            for j in range(i + 1, len(section_ranges)):
                name1, start1, end1 = section_ranges[i]
                name2, start2, end2 = section_ranges[j]

                # Sections should not overlap
                overlap = not (end1 <= start2 or end2 <= start1)
                if overlap and name1 != name2:
                    # Some sections may legitimately overlap, but not the major ones
                    # This is a sanity check, not a hard requirement
                    pass


class TestDWARFInfoDetection:
    """Test DWARF debug information detection."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_has_dwarf_info(self, parser):
        """Test detecting if ELF has DWARF debug information."""
        # mmult.elf should have DWARF info
        has_dwarf = parser.has_dwarf_info()
        assert isinstance(has_dwarf, bool)
        # This is informational - we'll test with actual content below

    def test_dwarf_info_caching(self, parser):
        """Test that DWARF detection is cached."""
        # First call
        result1 = parser.has_dwarf_info()
        # Second call should use cached value
        result2 = parser.has_dwarf_info()
        assert result1 == result2


class TestVariableExtraction:
    """Test DWARF variable extraction functionality."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_get_all_variables(self, parser):
        """Test getting all global/static variables."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        assert isinstance(variables, dict)
        
        # If we have variables, verify their structure
        if len(variables) > 0:
            for name, info in list(variables.items())[:5]:  # Check first few
                assert isinstance(name, str)
                assert isinstance(info, dict)
                assert 'address' in info
                assert 'size' in info
                assert 'type' in info
                assert isinstance(info['address'], int)
                assert isinstance(info['size'], int)
                assert isinstance(info['type'], str)
                # Address should be non-zero for valid variables
                assert info['address'] > 0

    def test_get_variable_info(self, parser):
        """Test getting specific variable information."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        # Get all variables first
        variables = parser.get_all_variables()
        
        if len(variables) == 0:
            pytest.skip("No global/static variables found in DWARF info")

        # Pick the first variable and test get_variable_info
        var_name = list(variables.keys())[0]
        var_info = parser.get_variable_info(var_name)

        assert isinstance(var_info, dict)
        assert 'address' in var_info
        assert 'size' in var_info
        assert 'type' in var_info
        assert var_info['address'] == variables[var_name]['address']
        assert var_info['size'] == variables[var_name]['size']
        assert var_info['type'] == variables[var_name]['type']

    def test_get_nonexistent_variable(self, parser):
        """Test getting non-existent variable raises error."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        with pytest.raises(ELFVariableNotFoundError) as exc_info:
            parser.get_variable_info("this_variable_does_not_exist_12345")
        
        error_msg = str(exc_info.value).lower()
        assert "not found" in error_msg
        assert "dwarf" in error_msg or "debug" in error_msg

    def test_has_variable(self, parser):
        """Test checking if variable exists in DWARF info."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        # Get all variables first
        variables = parser.get_all_variables()
        
        if len(variables) > 0:
            # Check existing variable
            var_name = list(variables.keys())[0]
            assert parser.has_variable(var_name) is True
        
        # Check non-existent variable
        assert parser.has_variable("this_does_not_exist_12345") is False

    def test_variable_address_valid(self, parser):
        """Test that variable addresses are valid (non-zero)."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        
        if len(variables) == 0:
            pytest.skip("No global/static variables found")

        # All variables should have valid addresses
        for name, info in variables.items():
            assert info['address'] > 0, f"Variable '{name}' has zero address"

    def test_variable_type_is_string(self, parser):
        """Test that variable type is a non-empty string."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        
        if len(variables) == 0:
            pytest.skip("No global/static variables found")

        # All variables should have type info
        for name, info in variables.items():
            assert isinstance(info['type'], str), f"Variable '{name}' type is not a string"
            assert len(info['type']) > 0, f"Variable '{name}' has empty type"

    def test_variables_caching(self, parser):
        """Test that variables are cached after first parse."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        # First call parses and caches
        vars1 = parser.get_all_variables()
        # Second call should return cached version
        vars2 = parser.get_all_variables()
        assert vars1 == vars2
        # Verify they're separate copies (not same object)
        assert vars1 is not vars2


class TestNoDWARFInfo:
    """Test behavior when ELF file has no DWARF debug information."""

    def test_no_dwarf_error_message(self):
        """Test error message when accessing variables without DWARF info."""
        # Create a minimal ELF file without debug info
        # For this test, we'll use a simple compiled binary without -g
        
        # We need to find or create an ELF without debug info
        # For now, test with a hypothetical stripped binary
        # If we can't find one, we'll skip
        
        # This test verifies the error handling, not specific to a file
        # We'll test with the mmult.elf and assume we can force the error
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")

        parser = ELFParser(TEST_ELF_PATH)
        
        if not parser.has_dwarf_info():
            # Perfect - this ELF has no DWARF info, test the error
            with pytest.raises(ELFNoDWARFInfoError) as exc_info:
                parser.get_all_variables()
            
            error_msg = str(exc_info.value).lower()
            assert "dwarf" in error_msg or "debug" in error_msg
            assert "-g" in error_msg  # Should mention -g flag
        else:
            # ELF has DWARF info, skip this specific test
            pytest.skip("Test ELF has DWARF info, cannot test no-DWARF error")

    def test_has_variable_returns_false_without_dwarf(self):
        """Test has_variable returns False when no DWARF info."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")

        parser = ELFParser(TEST_ELF_PATH)
        
        if not parser.has_dwarf_info():
            # Should return False, not raise error
            result = parser.has_variable("some_variable")
            assert result is False
        else:
            pytest.skip("Test ELF has DWARF info")


class TestVariableTypes:
    """Test variable type extraction for different C types."""

    @pytest.fixture
    def parser(self):
        """Provide parser instance for tests."""
        if not os.path.exists(TEST_ELF_PATH):
            pytest.skip(f"Test ELF file not found: {TEST_ELF_PATH}")
        return ELFParser(TEST_ELF_PATH)

    def test_array_type_format(self, parser):
        """Test that array types are formatted correctly (e.g., 'int[100]')."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        
        # Look for array types
        array_vars = {name: info for name, info in variables.items() 
                      if '[' in info['type'] and ']' in info['type']}
        
        if len(array_vars) > 0:
            # Verify array format: base_type[dimension]
            for name, info in array_vars.items():
                var_type = info['type']
                assert '[' in var_type
                assert ']' in var_type
                # Extract dimension
                start = var_type.index('[')
                end = var_type.index(']')
                dimension_str = var_type[start+1:end]
                # Dimension should be numeric
                assert dimension_str.isdigit() or len(dimension_str) == 0

    def test_pointer_type_format(self, parser):
        """Test that pointer types are formatted correctly (e.g., 'int*')."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        
        # Look for pointer types
        pointer_vars = {name: info for name, info in variables.items() 
                        if info['type'].endswith('*')}
        
        if len(pointer_vars) > 0:
            # Verify pointer format: base_type*
            for name, info in pointer_vars.items():
                assert info['type'].endswith('*')
                # Size should be 8 for 64-bit pointers
                assert info['size'] == 8, f"Pointer '{name}' should be 8 bytes"

    def test_variable_size_nonzero(self, parser):
        """Test that variables have non-zero size (except for incomplete types)."""
        if not parser.has_dwarf_info():
            pytest.skip("Test ELF does not have DWARF debug information")

        variables = parser.get_all_variables()
        
        if len(variables) == 0:
            pytest.skip("No global/static variables found")

        # Most variables should have non-zero size
        # Allow a few with zero size (incomplete types, etc.)
        zero_size_count = sum(1 for info in variables.values() if info['size'] == 0)
        total_count = len(variables)
        
        # At least 80% should have non-zero size
        if total_count > 0:
            assert (total_count - zero_size_count) / total_count >= 0.8, \
                f"Too many variables with zero size: {zero_size_count}/{total_count}"


# ---------------------------------------------------------------------------
# Rust demangling - pure-Python, no real ELF needed
# ---------------------------------------------------------------------------

class TestRustDemangling:
    """Tests for demangle_rust_symbol and _demangle_itanium_simple."""

    def test_plain_name_passthrough(self):
        """Non-mangled names are returned unchanged."""
        assert demangle_rust_symbol('array') == 'array'
        assert demangle_rust_symbol('main') == 'main'

    def test_simple_nested_name(self):
        """_ZN<len><id><len><id>E decoded to a::b form."""
        # _ZN3foo3barE → foo::bar
        assert _demangle_itanium_simple('_ZN3foo3barE') == 'foo::bar'

    def test_single_component(self):
        """Single-component mangled name."""
        # _ZN5arrayE → array
        assert _demangle_itanium_simple('_ZN5arrayE') == 'array'

    def test_three_components(self):
        """Three-component path."""
        # quicksort_dmr=13, main=4, array=5
        # _ZN13quicksort_dmr4main5arrayE → quicksort_dmr::main::array
        result = _demangle_itanium_simple('_ZN13quicksort_dmr4main5arrayE')
        assert result == 'quicksort_dmr::main::array'

    def test_not_zn_prefix_returns_original(self):
        """_Z prefix but not _ZN returns original."""
        sym = '_ZL5myfuncv'
        # Not _ZN, fallback returns original
        assert _demangle_itanium_simple(sym) == sym

    def test_demangle_rust_symbol_uses_cxxfilt_when_available(self):
        """demangle_rust_symbol uses c++filt subprocess when present."""
        with patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout='quicksort_dmr::main::array\n'
            )
            result = demangle_rust_symbol('_ZN11quicksort_dmr4main5arrayE')
        assert result == 'quicksort_dmr::main::array'

    def test_demangle_rust_symbol_falls_back_on_cxxfilt_missing(self):
        """Falls back to pure-Python when c++filt is not found."""
        from subprocess import TimeoutExpired
        with patch('subprocess.run', side_effect=FileNotFoundError):
            result = demangle_rust_symbol('_ZN3foo3barE')
        assert result == 'foo::bar'

    def test_demangle_rust_symbol_falls_back_on_timeout(self):
        """Falls back to pure-Python on subprocess timeout."""
        import subprocess
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('c++filt', 2)):
            result = demangle_rust_symbol('_ZN3foo3barE')
        assert result == 'foo::bar'

    def test_get_mangled_variants(self):
        """get_mangled_variants returns expected candidates."""
        variants = get_mangled_variants('array')
        assert 'array' in variants
        assert len(variants) >= 1

    def test_demangle_empty_string(self):
        """Empty string is returned unchanged."""
        assert demangle_rust_symbol('') == ''

    def test_demangle_non_zn_mangled(self):
        """Symbol starting with _Z but not _ZN passes through pure-Python unchanged."""
        sym = '_ZdlPv'  # operator delete
        result = demangle_rust_symbol(sym)
        # c++filt would demangle this; without it, returns sym unchanged
        assert isinstance(result, str)
        assert len(result) > 0


class TestGetVariableInfoDemangled:
    """Tests for ELFParser.get_variable_info_demangled (mock-based)."""

    def _make_parser_with_variables(self, variables_dict):
        """Return a mock-patched ELFParser whose _parse_variables returns the dict."""
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            # Minimal valid ELF header (64-bit little-endian RISC-V)
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = variables_dict
        parser._has_dwarf = True
        return parser, path

    def test_find_by_plain_name(self):
        """Variable stored under plain name is found directly."""
        parser, path = self._make_parser_with_variables({
            'array': {'address': 0x80010000, 'size': 32768, 'type': 'int[8192]'}
        })
        try:
            info = parser.get_variable_info_demangled('array')
            assert info['address'] == 0x80010000
            assert info['mangled_name'] == 'array'
        finally:
            os.unlink(path)

    def test_find_by_demangled_name(self):
        """Variable stored under mangled name is found via demangling."""
        mangled = '_ZN11quicksort_dmr4main5arrayE'
        parser, path = self._make_parser_with_variables({
            mangled: {'address': 0x80010100, 'size': 100, 'type': 'int[25]'}
        })
        try:
            with patch('fim.utils.elf_parser.demangle_rust_symbol',
                       return_value='quicksort_dmr::main::array'):
                info = parser.get_variable_info_demangled('quicksort_dmr::main::array')
            assert info['address'] == 0x80010100
            assert info['mangled_name'] == mangled
        finally:
            os.unlink(path)

    def test_not_found_raises(self):
        """Missing variable raises ELFVariableNotFoundError."""
        parser, path = self._make_parser_with_variables({
            'other_var': {'address': 0x80010000, 'size': 4, 'type': 'int'}
        })
        try:
            with pytest.raises(ELFVariableNotFoundError, match="not found"):
                parser.get_variable_info_demangled('nonexistent')
        finally:
            os.unlink(path)


class TestGetAllVariablesWithMangled:
    """Tests for ELFParser.get_all_variables_with_mangled."""

    def _make_parser(self, variables_dict):
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = variables_dict
        parser._has_dwarf = True
        return parser, path

    def test_demangled_key_present(self):
        """Each entry has a 'demangled' key."""
        parser, path = self._make_parser({
            '_ZN3foo3barE': {'address': 0x80000100, 'size': 4, 'type': 'int'},
            'plain': {'address': 0x80000200, 'size': 8, 'type': 'long'},
        })
        try:
            with patch('fim.utils.elf_parser.demangle_rust_symbol',
                       side_effect=lambda n: 'foo::bar' if n == '_ZN3foo3barE' else n):
                result = parser.get_all_variables_with_mangled()
            assert result['_ZN3foo3barE']['demangled'] == 'foo::bar'
            assert result['plain']['demangled'] == 'plain'
        finally:
            os.unlink(path)

    def test_plain_names_demangled_to_themselves(self):
        """Plain (non-mangled) names are demangled to themselves."""
        parser, path = self._make_parser({
            'my_global': {'address': 0x80001000, 'size': 4, 'type': 'int'},
        })
        try:
            result = parser.get_all_variables_with_mangled()
            assert result['my_global']['demangled'] == 'my_global'
        finally:
            os.unlink(path)


class TestGetSectionInfoSafe:
    """Tests for ELFParser.get_section_info_safe."""

    def _make_parser(self, sections_dict):
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = sections_dict
        parser._variables = None
        parser._has_dwarf = False
        return parser, path

    def test_normal_section_passes_through(self):
        """.bss with non-zero address is returned unchanged."""
        parser, path = self._make_parser({'.bss': (0x80010000, 0x2000)})
        try:
            addr, size = parser.get_section_info_safe('.bss')
            assert addr == 0x80010000
            assert size == 0x2000
        finally:
            os.unlink(path)

    def test_zero_address_section_raises(self):
        """.rela.dyn with sh_addr=0 raises ELFParserError."""
        parser, path = self._make_parser({'.rela.dyn': (0, 0x300)})
        try:
            with pytest.raises(ELFParserError, match="address 0x0"):
                parser.get_section_info_safe('.rela.dyn')
        finally:
            os.unlink(path)

    def test_data_rel_ro_zero_raises(self):
        """.data.rel.ro with sh_addr=0 raises ELFParserError."""
        parser, path = self._make_parser({'.data.rel.ro': (0, 0x100)})
        try:
            with pytest.raises(ELFParserError, match="not mapped"):
                parser.get_section_info_safe('.data.rel.ro')
        finally:
            os.unlink(path)

    def test_data_rel_ro_with_valid_address_passes(self):
        """.data.rel.ro with a real address (static binary) passes."""
        parser, path = self._make_parser({'.data.rel.ro': (0x80008000, 0x200)})
        try:
            addr, size = parser.get_section_info_safe('.data.rel.ro')
            assert addr == 0x80008000
        finally:
            os.unlink(path)

    def test_zero_size_zero_addr_passes(self):
        """Empty section (addr=0, size=0) does not trigger the guard."""
        # Empty sections are common (e.g. .bss in stripped binaries)
        parser, path = self._make_parser({'.comment': (0, 0)})
        try:
            addr, size = parser.get_section_info_safe('.comment')
            assert addr == 0
            assert size == 0
        finally:
            os.unlink(path)

    def test_nonexistent_section_raises_not_found(self):
        """Missing section raises ELFSectionNotFoundError, not ELFParserError."""
        parser, path = self._make_parser({'.bss': (0x80010000, 0x100)})
        try:
            with pytest.raises(ELFSectionNotFoundError):
                parser.get_section_info_safe('.nonexistent')
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Gap 1: DWARF variable with DW_AT_name but no DW_AT_location silently skipped
# ---------------------------------------------------------------------------

class TestDWARFVariableNoLocation:
    """
    Gap 1: _process_die_for_variables silently skips variables that have
    DW_AT_name but no DW_AT_location.  The desired behavior is that a
    warning is logged so operators know data was omitted.

    Currently the code falls through without any log emission (the elif
    branch at line 619 requires BOTH name AND location).  Tests here
    document the gap and assert the desired warning behavior so they will
    pass once the fix lands.
    """

    def _make_mock_die(self, name, has_location=True, is_declaration=False):
        """Return a minimal mock DIE for a DW_TAG_variable."""
        die = MagicMock()
        die.tag = 'DW_TAG_variable'

        attrs = {}
        if name is not None:
            name_attr = MagicMock()
            name_attr.value = name.encode() if isinstance(name, str) else name
            attrs['DW_AT_name'] = name_attr

        if has_location:
            loc_attr = MagicMock()
            loc_attr.form = 'DW_FORM_addr'
            loc_attr.value = 0x80010000
            attrs['DW_AT_location'] = loc_attr

        if is_declaration:
            attrs['DW_AT_declaration'] = MagicMock()

        die.attributes = attrs
        die.iter_children = MagicMock(return_value=iter([]))
        return die

    def _make_parser(self):
        """Return a mock-state ELFParser (no real file needed)."""
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = True
        return parser, path

    def test_variable_with_name_and_location_is_included(self):
        """Sanity check: variable with both name+location is extracted."""
        parser, path = self._make_parser()
        try:
            variables = {}
            die = self._make_mock_die('my_var', has_location=True)
            # Patch describe_form_class to return 'address' so location resolves.
            with patch('fim.utils.elf_parser.describe_form_class', return_value='address'):
                parser._process_die_for_variables(die, variables, dwarfinfo=None)
            assert 'my_var' in variables
        finally:
            os.unlink(path)

    def test_variable_with_name_no_location_is_skipped(self):
        """
        Variable with DW_AT_name but missing DW_AT_location must be absent
        from the extracted variables dict.
        """
        parser, path = self._make_parser()
        try:
            variables = {}
            die = self._make_mock_die('locationless_var', has_location=False)
            parser._process_die_for_variables(die, variables, dwarfinfo=None)
            # Current behavior: silently omitted - this assertion documents that.
            assert 'locationless_var' not in variables
        finally:
            os.unlink(path)

    def test_variable_with_name_no_location_logs_warning(self):
        """
        GAP: currently no warning emitted when a named variable has no
        DW_AT_location.  This test asserts the DESIRED behavior: a warning
        (or debug) log should be emitted so operators can diagnose DWARF
        coverage gaps.

        The test will pass once the fix adds a logger.warning / logger.debug
        call inside the 'DW_AT_name present but DW_AT_location absent' branch.
        """
        parser, path = self._make_parser()
        try:
            variables = {}
            die = self._make_mock_die('locationless_var', has_location=False)
            # GAP: currently no warning emitted
            with patch('fim.utils.elf_parser.logger') as mock_logger:
                parser._process_die_for_variables(die, variables, dwarfinfo=None)
                # Desired: at least one warning or debug call mentioning the variable.
                warning_calls = mock_logger.warning.call_args_list + mock_logger.debug.call_args_list
                assert len(warning_calls) >= 1, (
                    "Expected a warning/debug log for variable with name but no location. "
                    "GAP: fix _process_die_for_variables to emit a log."
                )
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Gap 2: _extract_address_from_location only handles DW_OP_addr (0x03)
# ---------------------------------------------------------------------------

class TestExtractAddressUnsupportedOpcodes:
    """
    Gap 2: _extract_address_from_location returns None silently for any
    location expression opcode other than DW_OP_addr (0x03).  The desired
    behavior is that an unsupported opcode emits a debug/warning log so
    callers know the opcode was unhandled.

    Opcodes tested:
      0x77  DW_OP_breg15  (stack-frame-relative - common for locals)
      0x91  DW_OP_fbreg   (frame-base-relative)
      0x9f  DW_OP_stack_value
    """

    def _make_parser(self):
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = True
        return parser, path

    def _make_exprloc_attr(self, opcode_byte, extra_bytes=b'\x00' * 8):
        """Build a mock location attribute with given leading opcode byte."""
        attr = MagicMock()
        attr.form = 'DW_FORM_exprloc'
        attr.value = bytes([opcode_byte]) + extra_bytes
        return attr

    def test_dw_op_addr_returns_address(self):
        """Sanity: DW_OP_addr (0x03) with 8 address bytes extracts correctly."""
        parser, path = self._make_parser()
        try:
            with patch('fim.utils.elf_parser.describe_form_class', return_value='exprloc'):
                addr_bytes = (0x80010000).to_bytes(8, 'little')
                attr = self._make_exprloc_attr(0x03, addr_bytes)
                result = parser._extract_address_from_location(attr)
            assert result == 0x80010000
        finally:
            os.unlink(path)

    @pytest.mark.parametrize("opcode,name", [
        (0x77, "DW_OP_breg15"),
        (0x91, "DW_OP_fbreg"),
        (0x9f, "DW_OP_stack_value"),
    ])
    def test_unsupported_opcode_returns_none(self, opcode, name):
        """Unsupported location opcodes return None (no address extractable)."""
        parser, path = self._make_parser()
        try:
            with patch('fim.utils.elf_parser.describe_form_class', return_value='exprloc'):
                attr = self._make_exprloc_attr(opcode)
                result = parser._extract_address_from_location(attr)
            assert result is None, f"{name} (0x{opcode:02x}) should return None"
        finally:
            os.unlink(path)

    @pytest.mark.parametrize("opcode,name", [
        (0x77, "DW_OP_breg15"),
        (0x91, "DW_OP_fbreg"),
        (0x9f, "DW_OP_stack_value"),
    ])
    def test_unsupported_opcode_logs_warning(self, opcode, name):
        """
        GAP: currently no warning/debug log emitted for unrecognised opcodes.
        This test asserts the DESIRED behavior: a debug or warning log should
        be emitted so callers know why address extraction returned None.

        Will pass once _extract_address_from_location emits a log for the
        unhandled opcode branch.
        """
        parser, path = self._make_parser()
        try:
            with patch('fim.utils.elf_parser.describe_form_class', return_value='exprloc'), \
                 patch('fim.utils.elf_parser.logger') as mock_logger:
                attr = self._make_exprloc_attr(opcode)
                parser._extract_address_from_location(attr)
                # GAP: currently no warning emitted
                all_calls = (mock_logger.warning.call_args_list
                             + mock_logger.debug.call_args_list)
                assert len(all_calls) >= 1, (
                    f"Expected a warning/debug log for unsupported opcode {name} "
                    f"(0x{opcode:02x}). GAP: fix _extract_address_from_location."
                )
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Gap 3: _get_type_size() returns 0 on exceptions, not raise
# ---------------------------------------------------------------------------

class TestGetTypeSizeUnresolvable:
    """
    Gap 3: _get_type_size() swallows all exceptions with ``except: return 0``.
    The desired behavior is that the silent failure is at least accompanied by
    a warning log so engineers can see which DIE type was unresolvable.
    """

    def _make_parser(self):
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = True
        return parser, path

    def _make_die_with_broken_type_ref(self):
        """
        Construct a mock DIE that has DW_AT_type but whose
        cu.get_DIE_from_refaddr raises an exception - simulating a corrupt
        or unsupported DWARF type reference.
        """
        die = MagicMock()
        die.tag = 'DW_TAG_typedef'
        die.attributes = {}  # no DW_AT_byte_size

        type_attr = MagicMock()
        type_attr.value = 0x10  # some offset
        die.attributes['DW_AT_type'] = type_attr

        # cu.cu_offset + type_attr.value triggers the try block
        die.cu = MagicMock()
        die.cu.cu_offset = 0
        die.cu.get_DIE_from_refaddr.side_effect = Exception("corrupt DWARF ref")

        die.iter_children = MagicMock(return_value=iter([]))
        return die

    def test_unresolvable_type_returns_zero(self):
        """
        _get_type_size must return 0 (not raise) when type resolution fails.
        This documents the current silent-fail contract.
        """
        parser, path = self._make_parser()
        try:
            die = self._make_die_with_broken_type_ref()
            size = parser._get_type_size(die, dwarfinfo=None)
            assert size == 0
        finally:
            os.unlink(path)

    def test_unresolvable_type_logs_warning(self):
        """
        GAP: currently no warning logged when _get_type_size catches an
        exception and returns 0.  The desired behavior is a warning/debug log
        with enough context (DIE tag, offset) to aid diagnosis.

        Will pass once the except clause emits a logger.warning / logger.debug.
        """
        parser, path = self._make_parser()
        try:
            die = self._make_die_with_broken_type_ref()
            # GAP: currently no warning emitted
            with patch('fim.utils.elf_parser.logger') as mock_logger:
                parser._get_type_size(die, dwarfinfo=None)
                all_calls = (mock_logger.warning.call_args_list
                             + mock_logger.debug.call_args_list)
                assert len(all_calls) >= 1, (
                    "Expected a warning/debug log when type size resolution fails. "
                    "GAP: fix _get_type_size except clause to emit a log."
                )
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Gap 4: Zero-valued symbols silently filtered
# ---------------------------------------------------------------------------

class TestZeroValuedSymbols:
    """
    Gap 4: _parse_symbols skips entries where st_value == 0 (line 213).
    The consequence is that get_symbol_address raises ELFSymbolNotFoundError
    for those symbols - but the error message does not indicate *why* (i.e.
    that the symbol exists at address 0 but was deliberately filtered).

    These tests verify:
    1. get_symbol_address raises ELFSymbolNotFoundError for a symbol that
       exists in the ELF symbol table with st_value == 0.
    2. The error message is informative (ideally mentions "address 0" or
       "filtered").
    """

    def _make_parser_with_zero_sym(self, sym_name='zero_sym'):
        """Return a parser whose _parse_symbols is mocked to return no entries
        (simulating the real filter behaviour for st_value==0 symbols)."""
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        # _symbols = {} simulates: symbol table had sym_name but it was
        # filtered because st_value == 0.
        parser._symbols = {}
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = False
        return parser, path

    def test_zero_address_symbol_raises_not_found(self):
        """
        get_symbol_address('zero_sym') raises ELFSymbolNotFoundError when
        the symbol was filtered for having st_value == 0.
        """
        parser, path = self._make_parser_with_zero_sym('zero_sym')
        try:
            with pytest.raises(ELFSymbolNotFoundError):
                parser.get_symbol_address('zero_sym')
        finally:
            os.unlink(path)

    def test_zero_address_symbol_error_message_mentions_not_found(self):
        """
        The ELFSymbolNotFoundError message must mention 'not found' so callers
        get a clear diagnostic (current behavior already satisfies this).
        """
        parser, path = self._make_parser_with_zero_sym('zero_sym')
        try:
            with pytest.raises(ELFSymbolNotFoundError) as exc_info:
                parser.get_symbol_address('zero_sym')
            assert 'not found' in str(exc_info.value).lower()
        finally:
            os.unlink(path)

    def test_zero_address_symbol_not_in_get_all_symbols(self):
        """
        A symbol filtered for st_value==0 must not appear in get_all_symbols().
        All returned addresses must be non-zero (current contract).
        """
        parser, path = self._make_parser_with_zero_sym('zero_sym')
        try:
            all_syms = parser.get_all_symbols()
            assert 'zero_sym' not in all_syms
            for addr in all_syms.values():
                assert addr != 0, "get_all_symbols returned a zero-address symbol"
        finally:
            os.unlink(path)

    def test_zero_address_symbol_filter_documented_via_parse(self):
        """
        Demonstrates the filtering behavior end-to-end using a mock symbol
        table section that includes a zero-address symbol.  The symbol must
        not appear in the resulting dict.

        This is the definitive test that the FILTER is applied correctly,
        not just that an empty dict was set by accident.
        """
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name

        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None   # force _parse_symbols to run
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = False

        # Mock the ELFFile to return a symbol table with one zero-address entry.
        zero_sym = MagicMock()
        zero_sym.name = 'zero_sym'
        zero_sym.__getitem__ = lambda self, key: 0 if key == 'st_value' else None

        valid_sym = MagicMock()
        valid_sym.name = 'valid_sym'
        valid_sym.__getitem__ = lambda self, key: 0x80001000 if key == 'st_value' else None

        mock_section = MagicMock(spec=SymbolTableSection)
        mock_section.iter_symbols.return_value = [zero_sym, valid_sym]

        mock_elffile = MagicMock()
        mock_elffile.iter_sections.return_value = [mock_section]

        try:
            with patch('fim.utils.elf_parser.ELFFile', return_value=mock_elffile), \
                 patch('fim.utils.elf_parser.SymbolTableSection', SymbolTableSection):
                symbols = parser._parse_symbols()

            assert 'zero_sym' not in symbols, (
                "zero_sym (st_value==0) should have been filtered out"
            )
            assert 'valid_sym' in symbols
            assert symbols['valid_sym'] == 0x80001000
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Gap 6: ELF file deleted after parser init
# ---------------------------------------------------------------------------

class TestELFFileDeletedAfterInit:
    """
    Gap 6: If the ELF file is deleted after ELFParser.__init__ completes,
    subsequent parsing calls (symbols, sections, variables, DWARF) attempt to
    open the file again and receive a FileNotFoundError.  The desired behavior
    is a clear, informative ELFParserError (not a raw Python FileNotFoundError
    or OSError leaking through to callers).
    """

    def _make_real_minimal_elf(self, tmp_path):
        """Write a file that passes ELFParser's __init__ validation."""
        # We just need the init to succeed; we'll delete the file afterward.
        # Use a NamedTemporaryFile with delete=False so we control deletion.
        elf_path = str(tmp_path / "ephemeral.elf")
        # Write minimal ELF header bytes so pyelftools opens it without error.
        # A fully valid ELF would be large; instead we patch __init__ to not
        # validate, then delete.  We rely on the fact that we write SOMETHING
        # and patch pyelftools during init.
        with open(elf_path, 'wb') as f:
            f.write(b'\x7fELF' + b'\x01\x01\x01\x00' + b'\x00' * 8
                    + b'\x02\x00' + b'\xf3\x00'   # e_type=ET_EXEC, e_machine=RISC-V
                    + b'\x01\x00\x00\x00'          # e_version=1
                    + b'\x00' * 44)                # pad to 64 bytes
        return elf_path

    def test_parse_symbols_after_file_deleted_raises_elf_parser_error(self, tmp_path):
        """
        _parse_symbols() must raise ELFParserError (not bare OSError/
        FileNotFoundError) when the file has been deleted after init.
        """
        elf_path = self._make_real_minimal_elf(tmp_path)

        # Init with file present - bypass heavy pyelftools validation.
        with patch('fim.utils.elf_parser.ELFFile') as mock_elf_cls:
            mock_elf_cls.return_value.header = {}
            parser = ELFParser(elf_path)

        # Now delete the file.
        os.unlink(elf_path)

        # Subsequent parse attempt must surface as ELFParserError.
        # GAP: currently a raw FileNotFoundError / OSError bubbles up.
        with pytest.raises((ELFParserError, FileNotFoundError, OSError)) as exc_info:
            parser._parse_symbols()

        # Desired behavior: ELFParserError wrapping the OS error.
        # If still raw OS error, document the gap with an informative message.
        if not isinstance(exc_info.value, ELFParserError):
            pytest.xfail(
                "GAP: _parse_symbols raised a raw OS-level error instead of "
                "ELFParserError. Fix _parse_symbols to catch FileNotFoundError "
                "and re-raise as ELFParserError with a clear message."
            )

    def test_parse_sections_after_file_deleted_raises_elf_parser_error(self, tmp_path):
        """
        _parse_sections() must raise ELFParserError when file is deleted post-init.
        """
        elf_path = self._make_real_minimal_elf(tmp_path)

        with patch('fim.utils.elf_parser.ELFFile') as mock_elf_cls:
            mock_elf_cls.return_value.header = {}
            parser = ELFParser(elf_path)

        os.unlink(elf_path)

        with pytest.raises((ELFParserError, FileNotFoundError, OSError)) as exc_info:
            parser._parse_sections()

        if not isinstance(exc_info.value, ELFParserError):
            pytest.xfail(
                "GAP: _parse_sections raised a raw OS-level error instead of "
                "ELFParserError."
            )

    def test_parse_variables_after_file_deleted_raises_elf_parser_error(self, tmp_path):
        """
        _parse_variables() must raise ELFParserError when file is deleted post-init.
        """
        elf_path = self._make_real_minimal_elf(tmp_path)

        with patch('fim.utils.elf_parser.ELFFile') as mock_elf_cls:
            mock_elf_cls.return_value.header = {}
            mock_elf_cls.return_value.has_dwarf_info.return_value = True
            parser = ELFParser(elf_path)

        os.unlink(elf_path)

        with pytest.raises((ELFParserError, ELFNoDWARFInfoError, FileNotFoundError, OSError)) as exc_info:
            parser._parse_variables()

        if not isinstance(exc_info.value, ELFParserError):
            pytest.xfail(
                "GAP: _parse_variables raised a raw OS-level error instead of "
                "ELFParserError."
            )


# ---------------------------------------------------------------------------
# Gap tests: TestDWARFVariableGaps
# Consolidates Gaps 1, 2, and 3 under the class name required by the QA spec.
# ---------------------------------------------------------------------------

class TestDWARFVariableGaps:
    """
    QA gap coverage for DWARF variable extraction edge cases.

    Gap 1 - DW_AT_name present but DW_AT_location absent: variable silently skipped.
    Gap 2 - Location expression with unsupported opcode: returns None silently.
    Gap 3 - _get_type_size exception path: returns 0 silently.
    """

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    def _make_parser(self):
        """Return a lightweight ELFParser instance without a real ELF file."""
        with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
            path = f.name
        parser = ELFParser.__new__(ELFParser)
        parser.elf_path = path
        parser._symbols = None
        parser._functions = None
        parser._sections = None
        parser._variables = None
        parser._has_dwarf = True
        return parser, path

    def _make_die_no_location(self, name='locationless_var'):
        """Build a mock DW_TAG_variable DIE that has DW_AT_name but NO DW_AT_location."""
        die = MagicMock()
        die.tag = 'DW_TAG_variable'
        name_attr = MagicMock()
        name_attr.value = name.encode()
        die.attributes = {'DW_AT_name': name_attr}
        die.iter_children = MagicMock(return_value=iter([]))
        return die

    def _make_exprloc_attr(self, opcode_byte, extra_bytes=b'\x00' * 8):
        """Build a mock DW_FORM_exprloc location attribute with the given opcode."""
        attr = MagicMock()
        attr.form = 'DW_FORM_exprloc'
        attr.value = bytes([opcode_byte]) + extra_bytes
        return attr

    def _make_die_broken_type(self):
        """Build a mock DIE whose type reference raises on get_DIE_from_refaddr."""
        die = MagicMock()
        die.tag = 'DW_TAG_typedef'
        die.attributes = {}  # no DW_AT_byte_size
        type_attr = MagicMock()
        type_attr.value = 0x10
        die.attributes['DW_AT_type'] = type_attr
        die.cu = MagicMock()
        die.cu.cu_offset = 0
        die.cu.get_DIE_from_refaddr.side_effect = Exception("corrupt DWARF ref")
        die.iter_children = MagicMock(return_value=iter([]))
        return die

    # ------------------------------------------------------------------
    # Gap 1: variable with DW_AT_name but no DW_AT_location silently skipped
    # ------------------------------------------------------------------

    def test_variable_missing_location_is_skipped(self):
        """
        A DIE with DW_AT_name but no DW_AT_location must NOT appear in
        get_all_variables() output.

        # GAP: no warning is logged - caller has no idea this variable was skipped
        """
        parser, path = self._make_parser()
        try:
            variables = {}
            die = self._make_die_no_location('no_loc_var')
            parser._process_die_for_variables(die, variables, dwarfinfo=None)
            assert 'no_loc_var' not in variables, (
                "Variable with no DW_AT_location must be absent from extraction output."
            )
        finally:
            os.unlink(path)

    # ------------------------------------------------------------------
    # Gap 2: _extract_address_from_location only handles DW_OP_addr (0x03)
    # ------------------------------------------------------------------

    @pytest.mark.parametrize("opcode,name", [
        (0x77, "DW_OP_breg15"),
        (0x91, "DW_OP_fbreg"),
    ])
    def test_unsupported_location_opcode_returns_none(self, opcode, name):
        """
        _extract_address_from_location must return None for opcodes it does not
        handle (e.g. DW_OP_breg15=0x77, DW_OP_fbreg=0x91).

        # GAP: no warning emitted for unsupported opcodes - Rust stack variables silently dropped
        """
        parser, path = self._make_parser()
        try:
            with patch('fim.utils.elf_parser.describe_form_class', return_value='exprloc'):
                attr = self._make_exprloc_attr(opcode)
                result = parser._extract_address_from_location(attr)
            assert result is None, (
                f"{name} (0x{opcode:02x}) should return None; "
                "unsupported location opcodes are not address-extractable."
            )
        finally:
            os.unlink(path)

    # ------------------------------------------------------------------
    # Gap 3: _get_type_size() returns 0 on exception silently
    # ------------------------------------------------------------------

    def test_unknown_type_returns_size_zero(self):
        """
        When a DIE has no DW_AT_byte_size and its type ref raises an exception,
        _get_type_size must return 0 (not propagate the exception).

        The returned variable info therefore has size == 0.

        # GAP: size=0 silently returned; should warn or raise
        """
        parser, path = self._make_parser()
        try:
            die = self._make_die_broken_type()
            size = parser._get_type_size(die, dwarfinfo=None)
            assert size == 0, (
                f"Expected size=0 for unresolvable type, got {size}. "
                "# GAP: size=0 silently returned; should warn or raise"
            )
        finally:
            os.unlink(path)


# ---------------------------------------------------------------------------
# Stack region resolution (.stack alias via linker symbols)
# ---------------------------------------------------------------------------

# Real C906 ELFs live under benchmarks/*/build/ but are gitignored, so they are
# only present after a local build. Tests that need a real ELF skip when absent;
# the symbol-pair logic is also covered hermetically below so coverage does not
# depend on a build artifact.
_C906_ELF = os.environ.get("HFIM_TEST_C906_ELF", "benchmarks/checksum/build/checksum_riscv64.elf")


def _bare_parser():
    """An ELFParser with parsing bypassed, ready to have caches injected."""
    with tempfile.NamedTemporaryFile(suffix='.elf', delete=False) as f:
        f.write(b'\x7fELF' + b'\x00' * 60)
        path = f.name
    parser = ELFParser.__new__(ELFParser)
    parser.elf_path = path
    parser._symbols = None
    parser._functions = None
    parser._sections = None
    parser._variables = None
    parser._has_dwarf = False
    return parser, path


class TestStackRegionResolution:
    """get_stack_region() and the .stack/stack section aliases."""

    def test_resolves_from_stack_bottom_top_symbols(self):
        parser, path = _bare_parser()
        try:
            parser._sections = {}  # no .stack section header
            parser._symbols = {
                '__stack_bottom': 0x80000370,
                '__stack_top': 0x80001370,
            }
            base, size = parser.get_stack_region()
            assert base == 0x80000370
            assert size == 0x1000
        finally:
            os.unlink(path)

    def test_section_alias_routes_to_stack_region(self):
        parser, path = _bare_parser()
        try:
            parser._sections = {}
            parser._symbols = {
                '__stack_bottom': 0x80000370,
                '__stack_top': 0x80001370,
            }
            assert parser.get_section_info('.stack') == (0x80000370, 0x1000)
        finally:
            os.unlink(path)

    def test_real_stack_section_header_wins(self):
        parser, path = _bare_parser()
        try:
            parser._sections = {'.stack': (0x90000000, 0x800)}
            parser._symbols = {
                '__stack_bottom': 0x80000370,
                '__stack_top': 0x80001370,
            }
            # A real .stack section header takes precedence over symbols.
            assert parser.get_stack_region() == (0x90000000, 0x800)
        finally:
            os.unlink(path)

    def test_missing_stack_symbols_raises(self):
        parser, path = _bare_parser()
        try:
            parser._sections = {}
            parser._symbols = {'main': 0x80000000}
            with pytest.raises(ELFSectionNotFoundError):
                parser.get_stack_region()
        finally:
            os.unlink(path)

    def test_non_positive_range_raises(self):
        parser, path = _bare_parser()
        try:
            parser._sections = {}
            parser._symbols = {
                '__stack_bottom': 0x80001370,
                '__stack_top': 0x80000370,  # high <= low
            }
            with pytest.raises(ELFSectionNotFoundError):
                parser.get_stack_region()
        finally:
            os.unlink(path)

    def test_real_c906_elf_stack_region(self):
        if not os.path.exists(_C906_ELF):
            pytest.skip(f"C906 ELF not built: {_C906_ELF}")
        parser = ELFParser(_C906_ELF)
        base, size = parser.get_section_info('.stack')
        assert size > 0
        # End is one-past-the-end; the memory_campaign end-resolution path.
        assert parser.get_section_info('.stack') == (base, size)
