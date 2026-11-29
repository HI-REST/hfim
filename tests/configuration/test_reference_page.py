# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The configuration keys page is generated from the schema.

`hfim config keys --markdown` renders docs/reference/configuration-keys.md
from the Key Schema and fim/core/configuration/reference_docs.py. The page
data must list every Setting, no key the schema does not have, every field of
results/hooks/coprocess, exactly the retired keys, and for a key with a value
domain exactly the values the schema accepts. The page in this checkout (or
HFIM_DOCS_SOURCE) must equal the generator output.
"""
import os
import subprocess
import sys
from pathlib import Path

from fim.core.configuration import reference, schema

ROOT = Path(__file__).resolve().parents[2]
DOCS = Path(os.environ.get("HFIM_DOCS_SOURCE") or ROOT / "docs")
PAGE = DOCS / "reference" / "configuration-keys.md"


def test_the_page_data_agrees_with_the_schema():
    assert reference.disagreements() == []


def test_a_new_setting_without_a_row_is_reported(monkeypatch):
    extra = schema.Setting("brand_new_key", schema.Group.NEUTRAL, consumers=("x",))
    monkeypatch.setattr(schema, "SETTINGS", schema.SETTINGS + (extra,))
    assert "brand_new_key: a Setting the page does not list" in reference.disagreements()


def test_the_published_page_is_the_generated_one():
    assert PAGE.read_text() == reference.render(), (
        "reference/configuration-keys.md differs from `hfim config keys --markdown`; "
        "edit fim/core/configuration/reference_docs.py or the schema and regenerate")


def test_the_command_prints_the_page_alone():
    out = subprocess.run([sys.executable, "-m", "fim.cli", "config", "keys", "--markdown"],
                         capture_output=True, text=True, check=True, cwd=str(ROOT)).stdout
    assert out == reference.render()


def test_every_setting_is_in_the_key_listing():
    listed = {line.split()[0] for line in reference.keys_text().splitlines()}
    assert listed == {s.key for s in schema.SETTINGS}


def _row(key):
    from fim.core.configuration.reference_docs import SECTIONS
    return next(r for sec in SECTIONS for r in sec.rows if r.keys == (key,))


def _cells(key):
    """The rendered cells of a key's row: values, default, backends, meaning."""
    line = next(l for l in reference.render().splitlines() if l.startswith(f"| `{key}`"))
    return [c.strip() for c in line.strip("|").split("|")][1:5]


def test_rows_say_what_the_code_does():
    """Rows whose words the Key Schema cannot check, against the code."""
    from fim.core.gem5_launch import gem5_view
    # gem5 runs injections in parallel when num_workers > 1 (_gem5_parallel_prerun).
    assert "gem5" in _cells("num_workers")[2]
    # The faultlist draws the bits, so every backend flips them.
    assert _cells("multi_bit_count")[2] == "all"
    # gem5_view's default when the key is left out.
    assert _cells("cache_ecc_scope")[1] == f"`{gem5_view({}).cache_ecc_scope}`"
    # The C++ translates the address through the process page table.
    assert "virtual" in _cells("ruby_target_addr")[3]
    assert "VERIFY" not in _row("ruby_target_addr").meaning
    # lifecycle._maybe_recycle_coprocess restarts the coprocess, never a snapshot.
    assert "coprocess" in _cells("checkpoint.recycle_every")[3]
