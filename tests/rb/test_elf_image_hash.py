# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Golden key reads the loaded image of an ELF.

The fixtures are real SDK builds. checksum_riscv64_a.elf and _b.elf come
from the same source, built minutes apart: their files differ in the
build time of .fim_provenance and gcc's temporary object name, and their
loaded segments are byte for byte the same. checksum_aarch64.elf loads a
.note.gnu.build-id. The other cases are those files with bytes patched at
offsets pyelftools reads from them.
"""
import hashlib
import shutil
from pathlib import Path
from time import time_ns

import pytest
from elftools.elf.elffile import ELFFile

from fim.core.artifacts import RECORD_VERSION, ContentHasher
from fim.core.artifacts import hashing
from fim.core.artifacts.hashing import ELF_IMAGE, elf_image_fingerprint
from fim.core.artifacts.staleness import ELF_OUTPUTS
from tests.artifacts.conftest import Repo, make_service

FIXTURES = Path(__file__).with_name("fixtures")
RISCV_A = FIXTURES / "checksum_riscv64_a.elf"
RISCV_B = FIXTURES / "checksum_riscv64_b.elf"
AARCH64 = FIXTURES / "checksum_aarch64.elf"


def file_sha(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def copy(src: Path, tmp_path: Path, name: str = "") -> Path:
    dst = tmp_path / (name or src.name)
    shutil.copyfile(src, dst)
    return dst


def patch(path: Path, offset: int, data: bytes) -> None:
    with open(path, "r+b") as fh:
        fh.seek(offset)
        assert fh.read(len(data)) != data, "the patch must change the file"
        fh.seek(offset)
        fh.write(data)


def section(path: Path, name: str):
    """(file offset, size, data) of a section."""
    with open(path, "rb") as fh:
        s = ELFFile(fh).get_section_by_name(name)
        assert s is not None, f"{path.name} has no {name}"
        return s["sh_offset"], s["sh_size"], s.data()


def replace_in_section(path: Path, name: str, old: bytes, new: bytes) -> None:
    """Every occurrence of `old` inside one section, same length."""
    assert len(old) == len(new)
    offset, _, data = section(path, name)
    at = data.find(old)
    assert at >= 0, f"{old!r} not in {name}"
    while at >= 0:
        patch(path, offset + at, new)
        at = data.find(old, at + 1)


def symbol(path: Path, name: str):
    """(file offset of the symbol entry, its entry, the ELF structs)."""
    with open(path, "rb") as fh:
        elf = ELFFile(fh)
        symtab = elf.get_section_by_name(".symtab")
        for i, sym in enumerate(symtab.iter_symbols()):
            if sym.name == name:
                return symtab["sh_offset"] + i * symtab["sh_entsize"], sym.entry, elf.structs
    raise AssertionError(f"no symbol {name}")


def image(path: Path) -> str:
    return elf_image_fingerprint(path)


# -- what the loader does not read hashes the same ----------------------------

def test_two_builds_of_the_same_code_have_one_image():
    assert file_sha(RISCV_A) != file_sha(RISCV_B)
    assert image(RISCV_A) == image(RISCV_B)
    assert image(RISCV_A).startswith(f"{ELF_IMAGE}:")


def test_the_build_stamp_section_does_not_enter(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    _, _, data = section(elf, ".fim_provenance")
    assert b'"build_time"' in data
    replace_in_section(elf, ".fim_provenance", b"2026-04-23T11:16:04Z", b"2031-01-01T00:00:00Z")
    replace_in_section(elf, ".fim_provenance", b'"git_dirty":true', b'"git_dirty":null')
    assert file_sha(elf) != file_sha(RISCV_A)
    assert image(elf) == image(RISCV_A)


def test_the_temporary_object_name_does_not_enter(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    offset, entry, _ = symbol(elf, "ccgZXSyP.o")
    assert entry["st_info"]["type"] == "STT_FILE"
    replace_in_section(elf, ".strtab", b"ccgZXSyP.o", b"ccQQQQQQ.o")
    assert file_sha(elf) != file_sha(RISCV_A)
    assert image(elf) == image(RISCV_A)


def test_dwarf_paths_and_comment_do_not_enter(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    # Another build directory, as -g without a prefix map records it.
    for name in (".debug_line_str", ".debug_str"):
        replace_in_section(elf, name, b"/opt/fim", b"/srv/abc")
    assert image(elf) == image(RISCV_A)
    replace_in_section(elf, ".comment", b"12.2.0-14", b"12.2.0-99")
    assert file_sha(elf) != file_sha(RISCV_A)
    assert image(elf) == image(RISCV_A)


# -- what the loader reads hashes differently --------------------------------

def test_a_changed_loaded_byte_changes_it(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    offset, size, data = section(elf, ".text")
    patch(elf, offset + size // 2, bytes([data[size // 2] ^ 0x01]))
    assert image(elf) != image(RISCV_A)


def test_a_changed_entry_point_changes_it(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    with open(elf, "rb") as fh:
        e = ELFFile(fh)
        header, structs = e.header, e.structs
    header["e_entry"] += 4
    patch(elf, 0, structs.Elf_Ehdr.build(header))
    assert image(elf) != image(RISCV_A)


@pytest.mark.parametrize("field", ["p_vaddr", "p_paddr"])
def test_a_moved_segment_changes_it(tmp_path, field):
    elf = copy(RISCV_A, tmp_path)
    with open(elf, "rb") as fh:
        e = ELFFile(fh)
        index = next(i for i, s in enumerate(e.iter_segments()) if s["p_type"] == "PT_LOAD")
        phdr = e.get_segment(index).header
        at = e.header["e_phoff"] + index * e.header["e_phentsize"]
        structs = e.structs
    phdr[field] += 0x1000
    patch(elf, at, structs.Elf_Phdr.build(phdr))
    assert image(elf) != image(RISCV_A)


def test_a_changed_symbol_value_changes_it(tmp_path):
    elf = copy(RISCV_A, tmp_path)
    offset, entry, structs = symbol(elf, "checksum")
    entry["st_value"] += 8
    patch(elf, offset, structs.Elf_Sym.build(entry))
    assert image(elf) != image(RISCV_A)


def test_a_loaded_build_id_note_is_part_of_it(tmp_path):
    with open(AARCH64, "rb") as fh:
        e = ELFFile(fh)
        note = e.get_section_by_name(".note.gnu.build-id")
        load = next(s for s in e.iter_segments() if s["p_type"] == "PT_LOAD")
        assert load.section_in_segment(note), "the fixture's build id is loaded"
        offset, size = note["sh_offset"], note["sh_size"]
    elf = copy(AARCH64, tmp_path)
    last = AARCH64.read_bytes()[offset + size - 1]
    patch(elf, offset + size - 1, bytes([last ^ 0xFF]))            # the build id's last byte
    assert image(elf) != image(AARCH64)
    assert image(AARCH64).startswith(f"{ELF_IMAGE}:")


# -- the fallback and the cache -----------------------------------------------

def test_a_file_that_is_not_elf_falls_back_to_its_whole_content(tmp_path):
    text = tmp_path / "zephyr.elf"
    text.write_bytes(b"ELF" + b"int main(void) { return 0; }\n")
    assert image(text) == file_sha(text) == ContentHasher().hash_file(text)
    truncated = tmp_path / "truncated.elf"
    truncated.write_bytes(RISCV_A.read_bytes()[:200])                 # a header, no sections
    assert image(truncated) == file_sha(truncated)
    assert ContentHasher().hash_elf_image(tmp_path / "missing.elf") == "absent"
    with pytest.raises(FileNotFoundError):
        elf_image_fingerprint(tmp_path / "missing.elf")


def test_the_image_has_the_stat_keyed_cache(tmp_path, monkeypatch):
    elf = copy(RISCV_A, tmp_path)
    # Begin with a file old enough to exercise the persistent cache.
    monkeypatch.setattr(hashing, "time_ns", lambda: time_ns() + 3_000_000_000)
    cache = tmp_path / "hash-cache.json"
    hasher = ContentHasher(cache)
    first = hasher.hash_elf_image(elf)
    assert hasher.misses == 1
    assert hasher.hash_elf_image(elf) == first and hasher.hits == 1
    # The same file under the other method is another value, not a hit.
    assert hasher.hash_file(elf) == file_sha(elf) != first
    hasher.save()
    warm = ContentHasher(cache)
    assert warm.hash_elf_image(elf) == first and warm.misses == 0
    # A cache hit never decides alone: new bytes, new stat key, new value.
    monkeypatch.setattr(hashing, "time_ns", time_ns)
    offset, size, data = section(elf, ".text")
    patch(elf, offset, bytes([data[0] ^ 0x01]))
    assert warm.hash_elf_image(elf) != first


# -- where it lives and what uses it -------------------------------------------

def test_record_version_is_2():
    assert RECORD_VERSION == 2


def test_the_fingerprint_lives_in_hashing_and_the_allowlist_holds():
    assert hashing._elf_image.__module__ == "fim.core.artifacts.hashing"
    assert ContentHasher.hash_elf_image.__module__ == "fim.core.artifacts.hashing"
    from tests.artifacts.test_invariants import _fingerprint_lines
    assert _fingerprint_lines() == []


def _golden(svc, repo):
    return svc.record("golden", repo.request())


def test_the_golden_reads_the_image_of_program_elf_and_firmware(tmp_path):
    assert ELF_OUTPUTS == {"program_elf", "firmware"}
    repo = Repo(tmp_path / "repo")
    svc = make_service(repo)
    repo.build(svc)
    out = repo.root / "build" / "zephyr_pi"
    shutil.copyfile(RISCV_A, out / "zephyr.elf")
    shutil.copyfile(AARCH64, out / "hss.elf")
    shutil.copyfile(AARCH64, out / "sd.img")       # an ELF as Boot Image still hashes whole
    golden = _golden(svc, repo)
    assert golden.value_of("build_output", "program_elf") == image(RISCV_A)
    assert golden.value_of("build_output", "firmware") == image(AARCH64)
    assert golden.value_of("build_output", "boot_image") == file_sha(AARCH64)

    # The other build of the same code: the same Golden.
    shutil.copyfile(RISCV_B, out / "zephyr.elf")
    assert make_service(repo).record("golden", repo.request()).key == golden.key
    # A loaded byte: another Golden, and the difference names the method.
    elf = out / "zephyr.elf"
    offset, size, data = section(elf, ".text")
    patch(elf, offset, bytes([data[0] ^ 0x01]))
    changed = make_service(repo).record("golden", repo.request())
    assert changed.key != golden.key
    from fim.core.artifacts.records import differences
    (diff,) = differences(golden, changed)
    assert diff.name == "program_elf"
    assert diff.recorded.startswith(f"{ELF_IMAGE}:") and diff.current.startswith(f"{ELF_IMAGE}:")
