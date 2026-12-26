# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
ELF Parser for extracting symbol and section information from ELF files.

This module provides utilities for parsing RISC-V ELF files to extract:
- Symbol addresses (functions, variables)
- Section information (.text, .data, .bss)
- Function address mappings

Used by campaigns to:
- Resolve symbol names to addresses for breakpoint setting
- Validate memory ranges against section boundaries
- Extract function entry points for checkpoint creation
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any
from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection
from elftools.dwarf.die import DIE
from elftools.dwarf.descriptions import describe_form_class

logger = logging.getLogger(__name__)


class ELFParserError(Exception):
    """Base exception for ELF parser errors."""
    pass


class ELFFileNotFoundError(ELFParserError):
    """Raised when ELF file does not exist."""
    pass


class ELFSymbolNotFoundError(ELFParserError):
    """Raised when requested symbol is not found."""
    pass


class ELFSectionNotFoundError(ELFParserError):
    """Raised when requested section is not found."""
    pass


class ELFVariableNotFoundError(ELFParserError):
    """Raised when requested variable is not found in DWARF info."""
    pass


class ELFNoDWARFInfoError(ELFParserError):
    """Raised when ELF file does not contain DWARF debug information."""
    pass


def demangle_rust_symbol(mangled: str) -> str:
    """
    Demangle a Rust/C++ mangled symbol name to a human-readable form.

    Tries (in order):
    1. ``c++filt`` subprocess - available on any system with binutils/LLVM.
    2. Pure-Python regex fallback for the common Itanium ``_ZN…E`` pattern
       emitted by both rustc and g++.

    Args:
        mangled: Mangled symbol name (e.g. ``_ZN11quicksort3dmr4main5arrayE``).

    Returns:
        Demangled name, or the original *mangled* string if demangling fails.
    """
    # Fast-path: not a mangled symbol
    if not mangled.startswith('_Z'):
        return mangled

    # Try c++filt (covers both C++ and Rust new-style mangling)
    for tool in ('c++filt', 'llvm-cxxfilt'):
        try:
            result = subprocess.run(
                [tool, mangled],
                capture_output=True, text=True, timeout=2
            )
            if result.returncode == 0:
                demangled = result.stdout.strip()
                if demangled and demangled != mangled:
                    return demangled
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue

    # Pure-Python fallback: decode _ZN <len><id>... E pattern
    # Handles simple cases like _ZN3foo3barE → foo::bar
    return _demangle_itanium_simple(mangled)


def _demangle_itanium_simple(mangled: str) -> str:
    """
    Minimal pure-Python Itanium ABI demangler for ``_ZN…E`` nested names.

    Only handles the common case: ``_ZN`` followed by alternating
    ``<length><identifier>`` pairs terminated by ``E``.  Sufficient for
    Rust static/global symbols like ``_ZN11quicksort_dmr4mainE``.

    Returns the original string unchanged for anything it cannot parse.
    """
    if not mangled.startswith('_ZN'):
        return mangled

    inner = mangled[3:]  # strip _ZN
    # Strip trailing suffix (E, Ev, …)
    if 'E' in inner:
        inner = inner[:inner.rfind('E')]

    parts = []
    i = 0
    while i < len(inner):
        # Read decimal length prefix
        m = re.match(r'(\d+)', inner[i:])
        if not m:
            break
        length = int(m.group(1))
        i += len(m.group(1))
        parts.append(inner[i:i + length])
        i += length

    return '::'.join(parts) if parts else mangled


def get_mangled_variants(name: str) -> List[str]:
    """
    Return candidate mangled symbol names for a plain Rust identifier.

    For a name like ``array``, Rust may store it in DWARF as plain ``array``
    (local var) or with a namespace prefix.  This helper generates patterns
    that ``has_variable`` / ``get_variable_info`` can search by substring.

    Args:
        name: Plain (demangled) variable or function name.

    Returns:
        List of candidate names to try, most-specific first.
    """
    return [name, f'_{name}', f'__rust_{name}']


class ELFParser:
    """
    Parse ELF files to extract symbol and section information.

    This parser uses pyelftools to extract symbol addresses and section
    information from RISC-V ELF files. It provides methods for:
    - Getting symbol addresses by name
    - Extracting all function addresses
    - Getting section information (.text, .data, .bss)

    Example:
        parser = ELFParser("benchmarks/quicksort_dmr.elf")
        main_addr = parser.get_symbol_address("main")
        functions = parser.get_function_addresses()
        text_info = parser.get_section_info(".text")
    """

    # The stack is rarely a real ELF section -- on bare-metal C906 the linker
    # script reserves it between two symbols and never emits a .stack section
    # header. These are the symbol pairs we recognise, low address first then
    # high (one-past-the-end), tried in order. RISC-V stacks grow downward, so
    # __stack_top is the high end and __stack_bottom the low end.
    _STACK_SYMBOL_PAIRS = (
        ("__stack_bottom", "__stack_top"),
        ("_stack_bottom", "_stack_top"),
        ("__stack_start", "__stack_end"),
        ("_estack_bottom", "_estack"),
    )
    _STACK_SECTION_ALIASES = (".stack",)

    def __init__(self, elf_path: str, *, full_dwarf_extent: bool = False):
        """
        Initialize ELF parser with path to ELF file.

        Args:
            elf_path: Path to ELF file to parse
            full_dwarf_extent: Require constant array bounds and account for
                every element. Other readers retain their original sizes.

        Raises:
            ELFFileNotFoundError: If ELF file does not exist
            ELFParserError: If file is not a valid ELF file
        """
        if not os.path.exists(elf_path):
            raise ELFFileNotFoundError(f"ELF file not found: {elf_path}")

        self.elf_path = elf_path
        self._full_dwarf_extent = full_dwarf_extent
        self._symbols: Optional[Dict[str, int]] = None
        self._object_symbols: Optional[Dict[str, Tuple[int, int, bool]]] = None
        self._functions: Optional[Dict[str, int]] = None
        self._sections: Optional[Dict[str, Tuple[int, int]]] = None
        self._variables: Optional[Dict[str, Dict[str, Any]]] = None
        self._has_dwarf: Optional[bool] = None

        # Parse ELF file on initialization to validate it's a valid ELF
        try:
            with open(elf_path, 'rb') as f:
                self._elffile = ELFFile(f)
                # Force parsing to catch invalid ELF files early
                _ = self._elffile.header
        except Exception as e:
            raise ELFParserError(f"Failed to parse ELF file {elf_path}: {e}")

    def get_entry_point(self) -> int:
        """The ELF header's e_entry: where execution starts."""
        return self._elffile.header["e_entry"]

    def get_executable_range(self) -> Optional[Tuple[int, int]]:
        """[lo, hi) spanning every executable PT_LOAD segment, or None.

        The program's own code, at the addresses it runs from, as opposed
        to anything else the machine executes (a firmware, a bootloader, a
        ROM)."""
        with self._opened() as f:
            spans = [(seg["p_vaddr"], seg["p_vaddr"] + seg["p_memsz"])
                     for seg in ELFFile(f).iter_segments()
                     if seg["p_type"] == "PT_LOAD" and seg["p_flags"] & 0x1
                     and seg["p_memsz"] > 0]
        if not spans:
            return None
        return min(lo for lo, _ in spans), max(hi for _, hi in spans)

    def _opened(self):
        """The ELF file, open for reading; gone or unreadable since the
        parser was made is an ELFParserError, as any other bad ELF."""
        try:
            return open(self.elf_path, 'rb')
        except OSError as e:
            raise ELFParserError(f"Failed to parse ELF file {self.elf_path}: {e}") from e

    def _parse_symbols(self) -> Dict[str, int]:
        """
        Parse symbol table and cache results.

        Returns:
            Dict mapping symbol names to addresses
        """
        if self._symbols is not None:
            return self._symbols

        symbols = {}

        with self._opened() as f:
            elffile = ELFFile(f)

            # Iterate through all symbol table sections
            for section in elffile.iter_sections():
                if not isinstance(section, SymbolTableSection):
                    continue

                # Extract symbols from this section
                for symbol in section.iter_symbols():
                    # Only include symbols with valid addresses
                    if symbol['st_value'] != 0:
                        # Symbol names can have duplicates, keep first occurrence
                        if symbol.name and symbol.name not in symbols:
                            symbols[symbol.name] = symbol['st_value']

        self._symbols = symbols
        return symbols

    def _parse_object_symbols(self) -> Dict[str, Tuple[int, int, bool]]:
        """
        Parse the symbol table retaining size and data/code kind.

        Unlike _parse_symbols (which keeps only name -> st_value), this keeps
        the full (st_value, st_size, is_data) triple straight from the ELF
        symbol table -- the same data `objdump -t` / `readelf -s` print. This
        is the authoritative size for variable injection: it needs no DWARF /
        no -g, and is correct for arrays (st_size is the full byte extent, e.g.
        a float[4] reports 16, not the element size).

        Returns:
            Dict mapping symbol name to (address, size, is_data), where is_data
            is True for STT_OBJECT (variables) and False otherwise (STT_FUNC
            etc). First occurrence of a name wins, matching _parse_symbols.
        """
        if self._object_symbols is not None:
            return self._object_symbols

        objects: Dict[str, Tuple[int, int, bool]] = {}

        with self._opened() as f:
            elffile = ELFFile(f)

            for section in elffile.iter_sections():
                if not isinstance(section, SymbolTableSection):
                    continue

                for symbol in section.iter_symbols():
                    if symbol['st_value'] == 0 or not symbol.name:
                        continue
                    if symbol.name in objects:
                        continue
                    is_data = symbol['st_info']['type'] == 'STT_OBJECT'
                    objects[symbol.name] = (
                        symbol['st_value'],
                        symbol['st_size'],
                        is_data,
                    )

        self._object_symbols = objects
        return objects

    def _parse_functions(self) -> Dict[str, int]:
        """
        Parse symbol table for function symbols only.

        Returns:
            Dict mapping function names to entry addresses
        """
        if self._functions is not None:
            return self._functions

        functions = {}

        with self._opened() as f:
            elffile = ELFFile(f)

            # Iterate through all symbol table sections
            for section in elffile.iter_sections():
                if not isinstance(section, SymbolTableSection):
                    continue

                # Extract function symbols
                for symbol in section.iter_symbols():
                    # STT_FUNC = 2 (function symbol)
                    if symbol['st_info']['type'] == 'STT_FUNC' and symbol['st_value'] != 0:
                        if symbol.name and symbol.name not in functions:
                            functions[symbol.name] = symbol['st_value']

        self._functions = functions
        return functions

    def _parse_sections(self) -> Dict[str, Tuple[int, int]]:
        """
        Parse section headers and cache results.

        Returns:
            Dict mapping section names to (address, size) tuples
        """
        if self._sections is not None:
            return self._sections

        sections = {}

        with self._opened() as f:
            elffile = ELFFile(f)

            # Extract information for all sections
            for section in elffile.iter_sections():
                section_name = section.name
                if section_name:
                    address = section['sh_addr']
                    size = section['sh_size']
                    sections[section_name] = (address, size)

        self._sections = sections
        return sections

    def get_symbol_address(self, name: str) -> int:
        """
        Get address for a named symbol.

        Args:
            name: Symbol name to look up

        Returns:
            Address of the symbol

        Raises:
            ELFSymbolNotFoundError: If symbol is not found
        """
        symbols = self._parse_symbols()

        if name not in symbols:
            raise ELFSymbolNotFoundError(
                f"Symbol '{name}' not found in {self.elf_path}"
            )

        return symbols[name]

    def get_object_symbol(self, name: str) -> Tuple[int, int, bool]:
        """
        Resolve a symbol to (address, size, is_data) from the symbol table.

        This is the injection-sizing path for variable targeting: the size
        comes straight from the ELF `st_size` (no DWARF, no -g needed, correct
        for arrays). `is_data` is True for STT_OBJECT (a variable) and False
        for a code symbol (function/label).

        Args:
            name: Symbol name to look up.

        Returns:
            (address, size, is_data) tuple.

        Raises:
            ELFSymbolNotFoundError: If the symbol is not found.
        """
        objects = self._parse_object_symbols()

        if name not in objects:
            raise ELFSymbolNotFoundError(
                f"Symbol '{name}' not found in {self.elf_path}"
            )

        return objects[name]

    def get_function_addresses(self) -> Dict[str, int]:
        """
        Get all function symbols and their entry addresses.

        Returns:
            Dict mapping function names to entry point addresses
        """
        return self._parse_functions().copy()

    def get_stack_region(self) -> Tuple[int, int]:
        """
        Resolve the stack region as ``(start_address, size)``.

        Prefers a real ``.stack`` section header if the linker emitted one
        (rare). Otherwise falls back to the linker-symbol pairs in
        ``_STACK_SYMBOL_PAIRS`` (e.g. ``__stack_bottom`` / ``__stack_top``),
        which is how bare-metal C906 ELFs reserve the stack. Returns the
        region low-address first with size = high - low, matching the
        ``(addr, size)`` contract of ``get_section_info``.

        Raises:
            ELFSectionNotFoundError: If neither a .stack section nor any
                recognised stack-symbol pair is present.
        """
        sections = self._parse_sections()
        if ".stack" in sections:
            return sections[".stack"]

        symbols = self._parse_symbols()
        for low_sym, high_sym in self._STACK_SYMBOL_PAIRS:
            if low_sym in symbols and high_sym in symbols:
                low = symbols[low_sym]
                high = symbols[high_sym]
                if high <= low:
                    raise ELFSectionNotFoundError(
                        f"Stack symbols {low_sym}=0x{low:x} / {high_sym}=0x{high:x} "
                        f"do not form a positive range in {self.elf_path}"
                    )
                return (low, high - low)

        tried = ", ".join(f"{lo}/{hi}" for lo, hi in self._STACK_SYMBOL_PAIRS)
        raise ELFSectionNotFoundError(
            f"No .stack section and no recognised stack-symbol pair "
            f"(tried {tried}) in {self.elf_path}. Provide numeric "
            "memory_start/memory_end for the stack region instead."
        )

    def get_section_info(self, name: str) -> Tuple[int, int]:
        """
        Get section information by name.

        Args:
            name: Section name (e.g., '.text', '.data', '.bss'). The alias
                '.stack' resolves to the stack region via get_stack_region()
                (linker symbols) when no .stack section header exists.

        Returns:
            Tuple of (start_address, size)

        Raises:
            ELFSectionNotFoundError: If section is not found
        """
        if name in self._STACK_SECTION_ALIASES:
            return self.get_stack_region()

        sections = self._parse_sections()

        if name in sections:
            return sections[name]

        # Dotless-name fallback. Zephyr's linker emits sections
        # WITHOUT the leading dot ('text', 'data', 'rodata', 'bss')
        # instead of the SysV '.text' convention. When a dotted name is
        # requested and absent, try the dotless variant so an RTOS ELF
        # resolves through the same generic path as a bare-metal one. Only
        # triggers as a fallback - dotted sections still win when present,
        # so no existing benchmark changes behaviour.
        if name.startswith('.'):
            dotless = name[1:]
            if dotless in sections:
                return sections[dotless]

        raise ELFSectionNotFoundError(
            f"Section '{name}' not found in {self.elf_path}"
        )

    def has_symbol(self, name: str) -> bool:
        """
        Check if symbol exists in ELF file.

        Args:
            name: Symbol name to check

        Returns:
            True if symbol exists, False otherwise
        """
        symbols = self._parse_symbols()
        return name in symbols

    def has_section(self, name: str) -> bool:
        """
        Check if section exists in ELF file.

        Args:
            name: Section name to check

        Returns:
            True if section exists, False otherwise
        """
        sections = self._parse_sections()
        return name in sections

    def get_all_sections(self) -> Dict[str, Tuple[int, int]]:
        """
        Get information for all sections.

        Returns:
            Dict mapping section names to (address, size) tuples
        """
        return self._parse_sections().copy()

    def get_all_symbols(self) -> Dict[str, int]:
        """
        Get all symbols and their addresses.

        Returns:
            Dict mapping symbol names to addresses
        """
        return self._parse_symbols().copy()

    def get_text_section(self) -> Tuple[int, int]:
        """
        Get .text section information (code section).

        Returns:
            Tuple of (start_address, size)

        Raises:
            ELFSectionNotFoundError: If .text section is not found
        """
        return self.get_section_info('.text')

    def get_executable_sections(self) -> Dict[str, Tuple[int, int]]:
        """Allocated sections holding code (SHF_ALLOC | SHF_EXECINSTR)."""
        out = {}
        with self._opened() as f:
            for sec in ELFFile(f).iter_sections():
                flags = sec['sh_flags']
                if flags & 0x2 and flags & 0x4 and sec['sh_size'] > 0:
                    out[sec.name] = (sec['sh_addr'], sec['sh_size'])
        return out

    def get_data_section(self) -> Tuple[int, int]:
        """
        Get .data section information (initialized data section).

        Returns:
            Tuple of (start_address, size)

        Raises:
            ELFSectionNotFoundError: If .data section is not found
        """
        return self.get_section_info('.data')

    def get_bss_section(self) -> Tuple[int, int]:
        """
        Get .bss section information (uninitialized data section).

        Returns:
            Tuple of (start_address, size)

        Raises:
            ELFSectionNotFoundError: If .bss section is not found
        """
        return self.get_section_info('.bss')

    def validate_memory_range(self, start_addr: int, size: int, section_name: str) -> bool:
        """
        Validate that a memory range falls within a section.

        Args:
            start_addr: Start address of range to validate
            size: Size of range in bytes
            section_name: Section name to validate against

        Returns:
            True if range is fully contained in section, False otherwise
        """
        try:
            section_start, section_size = self.get_section_info(section_name)
        except ELFSectionNotFoundError:
            return False

        end_addr = start_addr + size
        section_end = section_start + section_size

        return (start_addr >= section_start and
                end_addr <= section_end)

    def _check_has_dwarf(self) -> bool:
        """
        Check if ELF file contains DWARF debug information.

        Returns:
            True if DWARF info present, False otherwise
        """
        if self._has_dwarf is not None:
            return self._has_dwarf

        with self._opened() as f:
            elffile = ELFFile(f)
            self._has_dwarf = elffile.has_dwarf_info()

        return self._has_dwarf

    def _get_type_size(self, die: DIE, dwarfinfo, *, full_extent: bool = False) -> int:
        """
        Recursively determine the size of a type from a DIE.

        Args:
            die: The DIE representing the type
            dwarfinfo: DWARF info object for resolving references

        Returns:
            Size in bytes, or 0 if size cannot be determined
        """
        # Direct byte_size attribute
        if 'DW_AT_byte_size' in die.attributes:
            return die.attributes['DW_AT_byte_size'].value

        # A pointer's extent is independent of the object it points at.
        if full_extent and die.tag == 'DW_TAG_pointer_type':
            return die.cu['address_size']

        # DW_AT_type on an array points to its element. Do not return
        # that element's size as the size of the whole object.
        if full_extent and die.tag == 'DW_TAG_array_type':
            count = 1
            dimensions = 0
            for child in die.iter_children():
                if child.tag != 'DW_TAG_subrange_type':
                    continue
                dimensions += 1
                lower = child.attributes.get('DW_AT_lower_bound')
                length = child.attributes.get('DW_AT_count')
                upper = child.attributes.get('DW_AT_upper_bound')
                bound = length if length is not None else upper
                if (bound is None or describe_form_class(bound.form) != 'constant'
                        or (lower is not None and describe_form_class(lower.form) != 'constant')):
                    return 0
                n = (length.value if length is not None else
                     upper.value + 1 - (lower.value if lower is not None else 0))
                if type(n) is not int or n <= 0:
                    return 0
                count *= n
            if not dimensions or 'DW_AT_type' not in die.attributes:
                return 0
            element = die.get_DIE_from_attribute('DW_AT_type')
            return self._get_type_size(element, dwarfinfo, full_extent=True) * count

        # Follow type reference (typedef, pointer, etc.)
        if 'DW_AT_type' in die.attributes:
            type_attr = die.attributes['DW_AT_type']
            # Get the referenced DIE
            type_offset = type_attr.value + die.cu.cu_offset
            try:
                type_die = die.cu.get_DIE_from_refaddr(type_offset)
                return self._get_type_size(type_die, dwarfinfo, full_extent=full_extent)
            except Exception as e:
                logger.debug(f"Could not resolve type size from DW_AT_type reference: {e}")
                return 0

        # Pointer types typically pointer-sized (8 bytes for 64-bit)
        if die.tag == 'DW_TAG_pointer_type':
            return 8  # RISC-V 64-bit pointer size

        # Default for unknown types
        return 0

    def _get_type_name(self, die: DIE, dwarfinfo) -> str:
        """
        Get the name of a type from a DIE.

        Args:
            die: The DIE representing the type
            dwarfinfo: DWARF info object for resolving references

        Returns:
            Type name string (e.g., "int", "char[100]", "struct foo")
        """
        # Direct name attribute
        if 'DW_AT_name' in die.attributes:
            name = die.attributes['DW_AT_name'].value
            if isinstance(name, bytes):
                name = name.decode('utf-8', errors='ignore')
            return name

        # Follow type reference
        if 'DW_AT_type' in die.attributes:
            type_attr = die.attributes['DW_AT_type']
            type_offset = type_attr.value + die.cu.cu_offset
            try:
                type_die = die.cu.get_DIE_from_refaddr(type_offset)
                base_name = self._get_type_name(type_die, dwarfinfo)

                # Array type - append dimensions
                if die.tag == 'DW_TAG_array_type':
                    dimensions = []
                    for child in die.iter_children():
                        if child.tag == 'DW_TAG_subrange_type':
                            if 'DW_AT_upper_bound' in child.attributes:
                                upper = child.attributes['DW_AT_upper_bound'].value
                                dimensions.append(str(upper + 1))
                            elif 'DW_AT_count' in child.attributes:
                                count = child.attributes['DW_AT_count'].value
                                dimensions.append(str(count))
                    if dimensions:
                        return f"{base_name}[{']['.join(dimensions)}]"

                # Pointer type
                if die.tag == 'DW_TAG_pointer_type':
                    return f"{base_name}*"

                return base_name
            except:
                pass

        # Tag-based fallback names
        tag_names = {
            'DW_TAG_base_type': 'unknown_base_type',
            'DW_TAG_structure_type': 'struct',
            'DW_TAG_union_type': 'union',
            'DW_TAG_pointer_type': 'pointer',
            'DW_TAG_array_type': 'array',
        }
        return tag_names.get(die.tag, 'unknown_type')

    def _parse_variables(self) -> Dict[str, Dict[str, Any]]:
        """
        Parse DWARF debug information to extract global/static variable info.

        Returns:
            Dict mapping variable names to {address, size, type} dicts

        Raises:
            ELFNoDWARFInfoError: If ELF file does not contain DWARF info
        """
        if self._variables is not None:
            return self._variables

        if not self._check_has_dwarf():
            raise ELFNoDWARFInfoError(
                f"ELF file {self.elf_path} does not contain DWARF debug information. "
                "Compile with -g flag to include debug symbols."
            )

        variables = {}

        with self._opened() as f:
            elffile = ELFFile(f)
            dwarfinfo = elffile.get_dwarf_info()

            # Iterate through all compilation units
            for CU in dwarfinfo.iter_CUs():
                # Get the top DIE (DW_TAG_compile_unit)
                top_die = CU.get_top_DIE()

                # Recursively process DIEs in this CU
                self._process_die_for_variables(top_die, variables, dwarfinfo)

        self._variables = variables
        return variables

    def _process_die_for_variables(self, die: DIE, variables: Dict[str, Dict[str, Any]], dwarfinfo):
        """
        Recursively process a DIE to extract variable information.

        Args:
            die: DIE to process
            variables: Dict to populate with variable information
            dwarfinfo: DWARF info object for resolving references
        """
        # Only process DW_TAG_variable (global/static variables)
        if die.tag == 'DW_TAG_variable':
            # Skip declarations (we only want definitions)
            if 'DW_AT_declaration' in die.attributes:
                # This is just a declaration, not a definition
                pass
            # Named variable without a location - log so operators know it was skipped
            elif 'DW_AT_name' in die.attributes and 'DW_AT_location' not in die.attributes:
                name_attr = die.attributes['DW_AT_name'].value
                name = name_attr.decode('utf-8', errors='ignore') if isinstance(name_attr, bytes) else name_attr
                logger.debug(
                    f"Skipping variable '{name}': has DW_AT_name but no DW_AT_location "
                    f"(abstract/optimised-out variable or missing debug info)"
                )
            # Must have a name and location (location indicates a definition)
            elif 'DW_AT_name' in die.attributes and 'DW_AT_location' in die.attributes:
                name_attr = die.attributes['DW_AT_name'].value
                if isinstance(name_attr, bytes):
                    name = name_attr.decode('utf-8', errors='ignore')
                else:
                    name = name_attr

                # Extract address from location expression
                location_attr = die.attributes['DW_AT_location']
                address = self._extract_address_from_location(location_attr)

                if address is not None and address > 0:
                    # Get type information
                    var_type = 'unknown'
                    size = 0

                    if 'DW_AT_type' in die.attributes:
                        type_attr = die.attributes['DW_AT_type']
                        type_offset = type_attr.value + die.cu.cu_offset
                        try:
                            type_die = die.cu.get_DIE_from_refaddr(type_offset)
                            var_type = self._get_type_name(type_die, dwarfinfo)
                            size = self._get_type_size(
                                type_die, dwarfinfo, full_extent=self._full_dwarf_extent)
                        except:
                            pass

                    # Only add if we haven't seen this name (avoid duplicates)
                    if name not in variables:
                        variables[name] = {
                            'address': address,
                            'size': size,
                            'type': var_type,
                        }

        # Recursively process children
        for child in die.iter_children():
            self._process_die_for_variables(child, variables, dwarfinfo)

    def _extract_address_from_location(self, location_attr) -> Optional[int]:
        """
        Extract address from a DW_AT_location attribute.

        Args:
            location_attr: Location attribute from a DIE

        Returns:
            Address as integer, or None if cannot be extracted
        """
        # Location can be a location list or a simple expression
        form_class = describe_form_class(location_attr.form)

        if form_class == 'address':
            # Direct address
            return location_attr.value
        elif form_class in ('block', 'exprloc'):
            # Location expression (block of bytes or exprloc)
            # DW_FORM_exprloc is DWARF4+ equivalent of DW_FORM_block
            expr = location_attr.value
            if isinstance(expr, list):
                expr = bytes(expr)

            # DW_OP_addr (0x03) followed by address
            if len(expr) >= 9 and expr[0] == 0x03:
                # Extract little-endian 64-bit address
                addr_bytes = expr[1:9]
                address = int.from_bytes(addr_bytes, byteorder='little')
                return address
            # The same in a 32-bit ELF (RV32): a 4-byte address
            if len(expr) == 5 and expr[0] == 0x03:
                return int.from_bytes(expr[1:5], byteorder='little')
            # Unsupported opcode - log so Rust/C++ stack variables are visible in debug output
            logger.debug(
                f"Unsupported DWARF location opcode 0x{expr[0]:02x} - "
                f"register-indirect/stack variables not extracted "
                f"(only DW_OP_addr 0x03 is supported)"
            )
        elif form_class == 'loclistptr':
            # Location list - not supported for now (complex)
            return None

        return None

    def get_variable_info(self, name: str) -> Dict[str, Any]:
        """
        Get debug information for a global/static variable.

        Args:
            name: Variable name to look up

        Returns:
            Dict with keys: 'address', 'size', 'type'

        Raises:
            ELFNoDWARFInfoError: If ELF file does not contain DWARF info
            ELFVariableNotFoundError: If variable is not found
        """
        variables = self._parse_variables()

        if name not in variables:
            raise ELFVariableNotFoundError(
                f"Variable '{name}' not found in DWARF debug info of {self.elf_path}. "
                "Ensure the variable is global/static and the binary was compiled with -g."
            )

        return variables[name].copy()

    def get_all_variables(self) -> Dict[str, Dict[str, Any]]:
        """
        Get debug information for all global/static variables.

        Returns:
            Dict mapping variable names to {address, size, type} dicts

        Raises:
            ELFNoDWARFInfoError: If ELF file does not contain DWARF info
        """
        variables = self._parse_variables()
        # Return deep copy to prevent external modification
        return {name: info.copy() for name, info in variables.items()}

    def has_dwarf_info(self) -> bool:
        """
        Check if ELF file contains DWARF debug information.

        Returns:
            True if DWARF info present, False otherwise
        """
        return self._check_has_dwarf()

    def has_variable(self, name: str) -> bool:
        """
        Check if variable exists in DWARF debug info.

        Args:
            name: Variable name to check

        Returns:
            True if variable exists, False otherwise
        """
        try:
            variables = self._parse_variables()
            return name in variables
        except ELFNoDWARFInfoError:
            return False

    def get_all_variables_with_mangled(self) -> Dict[str, Dict[str, Any]]:
        """
        Get all global/static variables, including their raw DWARF name.

        For Rust binaries the DWARF ``DW_AT_name`` is often the *local*
        identifier (e.g. ``array``), not the full mangled path.  This method
        adds a ``'demangled'`` key computed by :func:`demangle_rust_symbol`
        so callers can present both forms.

        Returns:
            Dict mapping DWARF names to ``{address, size, type, demangled}``
            dicts.

        Raises:
            ELFNoDWARFInfoError: If ELF file does not contain DWARF info.
        """
        variables = self._parse_variables()
        result = {}
        for name, info in variables.items():
            entry = info.copy()
            entry['demangled'] = demangle_rust_symbol(name)
            result[name] = entry
        return result

    def get_variable_info_demangled(self, demangled_name: str) -> Dict[str, Any]:
        """
        Look up a variable by its demangled (human-readable) name.

        Walks all DWARF variables, demangles each name, and returns the first
        match.  Useful when the DWARF name is a mangled Rust symbol and the
        caller only knows the source-level name.

        Args:
            demangled_name: The source-level name to search for
                            (e.g. ``array``, ``quicksort_dmr::RESULT``).

        Returns:
            Dict with keys ``address``, ``size``, ``type``, ``mangled_name``.

        Raises:
            ELFNoDWARFInfoError: If ELF has no DWARF info.
            ELFVariableNotFoundError: If no variable with that demangled name.
        """
        variables = self._parse_variables()
        for mangled, info in variables.items():
            if demangle_rust_symbol(mangled) == demangled_name or mangled == demangled_name:
                entry = info.copy()
                entry['mangled_name'] = mangled
                return entry
        raise ELFVariableNotFoundError(
            f"Variable '{demangled_name}' not found (checked {len(variables)} DWARF entries). "
            "For Rust, ensure the binary was compiled with -g and check the exact "
            "DWARF name with get_all_variables()."
        )

    def get_section_info_safe(self, name: str) -> Tuple[int, int]:
        """
        Get section info, raising a clear error for zero-address sections.

        Sections like ``.rela.dyn`` and ``.data.rel.ro`` exist in
        position-independent executables but have ``sh_addr = 0`` because
        they are relocated at load time.  Injecting into address 0 is almost
        certainly wrong; this method surfaces that problem explicitly.

        Args:
            name: Section name.

        Returns:
            ``(start_address, size)`` tuple.

        Raises:
            ELFSectionNotFoundError: If section does not exist.
            ELFParserError: If section has address 0 (not mapped into memory).
        """
        addr, size = self.get_section_info(name)
        if addr == 0 and size > 0:
            raise ELFParserError(
                f"Section '{name}' has address 0x0 - it is a relocation/metadata "
                "section not mapped into the process address space. "
                "Fault injection into this section is not meaningful. "
                "Use '.data', '.bss', or '.data.rel.ro.local' for writable data."
            )
        return addr, size

    def __repr__(self) -> str:
        """String representation of ELF parser."""
        return f"ELFParser('{self.elf_path}')"


# Architecture detection: reads the ELF e_machine field and looks up the
# matching toolchain (QEMU binary, GDB binary, CPU, machine) from
# fim/configs/toolchains.json. It lives here because the golden-run and
# campaign code call it and the config files it reads are in fim/configs/.
_CONFIGS_DIR = Path(__file__).resolve().parent.parent / "configs"
TOOLCHAINS_PATH = _CONFIGS_DIR / "toolchains.json"
TOOLCHAINS_REMOTE_PATH = _CONFIGS_DIR / "toolchains.remote.json"

ARCH_NAMES = {
    0xF3: "riscv64",    # EM_RISCV
    0xB7: "aarch64",    # EM_AARCH64
    0x03: "x86",        # EM_386
    0x3E: "x86_64",     # EM_X86_64
    0x28: "arm",        # EM_ARM
    0x08: "mips",       # EM_MIPS
}


def _load_toolchains() -> dict:
    """Load toolchain config from fim/configs/toolchains[.remote].json.

    On Linux hosts (the deployed server target), prefer
    toolchains.remote.json when it exists - the default toolchains.json
    carries Mac/Homebrew paths suitable only for developer workstations.
    """
    from fim.core.machine_binding import toolchains_file
    override = toolchains_file()
    if override is not None:
        with override.open() as config:
            return json.load(config)

    candidates = []
    if sys.platform.startswith("linux") and TOOLCHAINS_REMOTE_PATH.exists():
        candidates.append(TOOLCHAINS_REMOTE_PATH)
    candidates.append(TOOLCHAINS_PATH)
    for path in candidates:
        if path.exists():
            with open(path) as f:
                return json.load(f)
    return {}


def validate_toolchain_profile(profile: dict) -> List[str]:
    """Check qemu_path/gdb_path in a toolchain profile actually resolve
    Returns human-readable problem strings; empty = OK.

    A profile can name a path that was right once and silently stopped
    being right (a QEMU build moved, a toolchain got reinstalled
    elsewhere) - detect_elf_arch's job is to state the toolchain a
    campaign will get, not just what config said it should be. Callers
    decide what "problems found" means for them; this only reports.
    """
    problems = []
    for key in ("qemu_path", "gdb_path"):
        path = profile.get(key)
        if not path:
            continue
        if not os.path.dirname(path):
            if shutil.which(path) is None:
                problems.append(f"{key} not found on PATH: {path}")
        elif not os.path.isfile(path):
            problems.append(f"{key} does not exist: {path}")
        elif not os.access(path, os.X_OK):
            problems.append(f"{key} is not executable: {path}")
    return problems


def detect_elf_arch(elf_path: str) -> dict:
    """Read ELF e_machine field and return toolchain profile from toolchains.json."""
    try:
        with open(elf_path, "rb") as f:
            f.seek(0x12)
            e_machine = int.from_bytes(f.read(2), "little")
        arch_name = ARCH_NAMES.get(e_machine)
        if arch_name is None:
            return {"error": f"unknown ELF architecture: e_machine=0x{e_machine:x}"}
        toolchains = _load_toolchains()
        profile = toolchains.get(arch_name)
        if profile is None:
            return {"name": arch_name, "error": f"no toolchain configured for {arch_name} - add it to {TOOLCHAINS_PATH}"}
        result = dict(profile)
        for key in ("qemu_path", "gdb_path"):
            command = result.get(key)
            if command and not os.path.dirname(command):
                result[key] = shutil.which(command) or command
        result["name"] = arch_name
        problems = validate_toolchain_profile(result)
        if problems:
            result["error"] = f"toolchain profile for {arch_name} is stale: " + "; ".join(problems)
        return result
    except Exception as e:
        return {"error": str(e)}
